"""Skill manifest generation and distribution for Kiln.

Provides the skill definition, configuration requirements, and tool
catalog so that AI agents can self-discover Kiln's capabilities without
manual SKILL.md file copying.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from kiln import plain_words as _plain_words
from kiln.bench import AGENT_LEARN_LINE
from kiln.cli_command import kiln_command
from kiln.curve_resolution import AGENT_ADVICE
from kiln.front_door import ANY_PART_LINE, KEYLESS_MAKE_LINE
from kiln.tiers_and_terms import ORDERING_LINE


def design_template_counts() -> dict[str, int]:
    """How many design templates of each kind this build actually ships.

    Derived, never written down.  The manifest said "18 templates" for
    both entries while the parametric library held 65 — the number was
    right about the design PATTERNS and silently wrong about the parts
    an agent can render, which is the half a caller reaches for.  A
    hand-maintained count in a capability map is a count that drifts.
    """
    try:
        from kiln.design_intelligence import (
            list_generatable_design_templates,
            list_public_design_templates,
        )

        return {
            "parametric_parts": len(list_generatable_design_templates()),
            "design_patterns": len(list_public_design_templates()),
        }
    except Exception:  # noqa: BLE001
        return {"parametric_parts": 0, "design_patterns": 0}


#: The catalog of Kiln's served tools, written by kiln-pro
#: (https://kiln3d.com) and bundled with this package.
_SERVED_CATALOG = Path(__file__).parent / "pro_tool_manifest.json"
#: The band that says what each plan keeps of a design's own history.
_HISTORY_BAND = "design_versions"


@lru_cache(maxsize=1)
def _served_catalog() -> dict[str, Any]:
    """The bundled served-tool catalog, or ``{}`` when it cannot be read."""
    try:
        catalog = json.loads(_SERVED_CATALOG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return catalog if isinstance(catalog, dict) else {}


def _pro_printer_clause() -> str:
    """How many printers Kiln Pro runs at once, from the caps licensing enforces."""
    from kiln.licensing import max_printers_for_tier

    cap = max_printers_for_tier("pro")
    if cap is None:
        return "No cap on printers."
    if cap > 1:
        return f"Up to {cap} printers at once."
    business = max_printers_for_tier("business")
    if business is None or business > 1:
        return "One printer at a time; running several at once starts at Business."
    return "One printer at a time."


def pro_tier_line() -> str:
    """What Kiln Pro adds, as the manifest's ``tiers["pro"]`` line.

    Every fact in it is read where it is kept, never restated here: the
    paid-tier summary and the design-history band from the served catalog,
    the printer cap from :mod:`kiln.licensing`, and the price from the pricing
    page the line links to.  Without a readable catalog the line keeps the
    printer cap and the link and names no capability.
    """
    from kiln.tiers_and_terms import PRICING_URL

    catalog = _served_catalog()
    said: list[str] = []
    summary = ((catalog.get("tiers") or {}).get("pro") or {}).get("benefits")
    if isinstance(summary, str) and summary.strip():
        said.append(summary.strip())
    band = next(
        (
            entry["band"]
            for entry in catalog.get("tools") or []
            if isinstance(entry, dict)
            and isinstance(entry.get("band"), dict)
            and entry["band"].get("domain") == _HISTORY_BAND
        ),
        {},
    )
    if isinstance(band.get("pro"), str) and band["pro"].strip():
        said.append(f"Version control: {band['pro'].strip()}.")
    said.append(_pro_printer_clause())
    said.append(PRICING_URL)
    return " ".join(said)


#: What an agent does when a person asks how a print is going, said the same on every surface that says it.
PRINT_UPDATE_LINE = (
    "When a person asks how a print is going, call `monitor_print` and show its report whole, "
    "every line as written, then add anything of your own after it."
)


@dataclass
class SkillManifest:
    """Machine-readable skill manifest for agent integration."""

    name: str = "kiln"
    version: str = ""  # populated from package version
    description: str = "3D printer control and monitoring via CLI and MCP"

    # Configuration requirements
    required_env: list[str] = field(
        default_factory=lambda: [
            "KILN_PRINTER_HOST",
            "KILN_PRINTER_API_KEY",
            "KILN_PRINTER_TYPE",
        ]
    )
    optional_env: list[str] = field(
        default_factory=lambda: [
            "KILN_PRINTER_MODEL",
            "KILN_PRINTER_SERIAL",
            "KILN_AUTONOMY_LEVEL",
            "KILN_HEATER_TIMEOUT",
            "KILN_MESHY_API_KEY",
            "KILN_TRIPO3D_API_KEY",
            "KILN_THIRDOS_API_KEY",
        ]
    )

    # Capabilities
    interfaces: list[str] = field(default_factory=lambda: ["cli", "mcp"])
    tool_count: int = 0  # populated dynamically
    mcp_capability_count: int = 0  # tools + prompts + resources
    safety_levels: list[str] = field(
        default_factory=lambda: [
            "safe",
            "guarded",
            "confirm",
            "emergency",
        ]
    )

    # Setup verification
    setup_command: str = field(default_factory=lambda: kiln_command("verify"))
    health_command: str = field(default_factory=lambda: kiln_command("status --json"))

    # Tool discovery — how agents find tools among 400+ MCP entries.
    # `total_tools_note` is computed from the live MCP registry at
    # construction time so the numbers can never drift from reality.
    discovery: dict[str, Any] = field(default_factory=lambda: _build_discovery_section())

    # Tier system — what paid tiers unlock
    tiers: dict[str, Any] = field(
        default_factory=lambda: {
            "free": (
                "Local printing, slicing, basic marketplace search, 1 "
                "printer. Free agents can still discover Pro/Business stubs "
                "via ToolSearch for upgrade messaging."
            ),
            "pro": pro_tier_line(),
            "business": (
                "Everything in Pro + fleet-wide ops (3 printers and 3 team "
                "seats included, metered to caps of 50 and 10), "
                "layer-scheduled speed adjustments, material "
                "compliance tracking, custom safety profiles, webhooks. "
                "$199/mo. https://kiln3d.com/pricing"
            ),
            "enterprise": (
                "Everything in Business + an uncapped fleet (50 printers "
                "included), SSO, RBAC, audit trails, lockable safety "
                "profiles, 99.9% uptime SLA. "
                "Custom-quoted. https://kiln3d.com/enterprise"
            ),
        }
    )

    # Agent behavioral guidance — how to use Kiln well
    agent_rules: list[str] = field(
        default_factory=lambda: [
            "ALWAYS use MCP tools instead of CLI commands (e.g. monitor_print() not 'kiln status').",
            "When monitor_print() returns a snapshot path, READ the image file and show it inline to the user.",
            "ALWAYS display the full monitoring report — never summarize or omit fields like cost estimate.",
            PRINT_UPDATE_LINE,
            "After generating a model, ALWAYS call preview_generated_model() to render multi-angle previews BEFORE printing.",
            "Check the bottom view in previews for bed adhesion issues (elephant's foot, insufficient contact).",
            "Use design_session(verb=\"start\", idea=\"...\") as the FIRST step for any new design — captures the user's saved goal at the duty / environment / materials / safety layer and drives generation, the audit, and the post-print review.",
            ANY_PART_LINE,
            "Saving something reusable has three kinds with different homes: a whole printable object is a design, a reusable mechanical edit or attachable part is a feature, a reusable visual layer (logo / photo / pattern) is a decoration — choose the kind before saving and ask the user if it's ambiguous.",
            "Use recommend_design_material() for material selection. When a user wants a FUNCTIONAL PART to their own dimensions, call find_design_templates(use_case) FIRST and offer a match unprompted — the parametric parts render locally for free through generate_from_template, no AI provider needed, and beat writing OpenSCAD from scratch.",
            "Before every print, look at the bed yourself: look_at_plate() hands you a picture. Ask the user whether the bed is clear only when the picture cannot tell you, and say what you could not see.",
            "Run preflight_check() before every print job.",
            "When any result carries `safety_notes`, show EVERY one to the user as written, before anything else about the part: never summarize, soften or leave one out. Notes under `owner_safety_notes` are the designer's own: show them under the designer's name, never as Kiln's. Ask an `open_question` once, as it is worded.",
            "Never guess on physical operations — look where Kiln can show you, and ask the user when you are still uncertain.",
            "For print failures: analyze_print_failure_smart() → get_recovery_plan() → retry_print_with_fix().",
            "Use ams_status() to check loaded AMS filaments before multi-color prints.",
            "During a print, await_print_completion follows it and hands you each report the user is owed (when the user asks between them, printer_status(detail=\"lite\") is a quick read and monitor_print the full report); ams_status carries no fault line. A fault the printer stops for rides EVERY tool result as `printer_fault` while Kiln's watchdog sees it standing — the moment you see one, stop and tell the user; polling will not clear it.",
            "After Kiln's code, plugins, or config change, call restart_server() to apply it — never tell the user to quit and reopen their client app.",
            "After a print starts, WATCH IT TO THE END by default: the start result carries a `watch` plan. Say its say_once sentence once, open the live monitor (monitor_print), then keep calling its wait tool (await_print_completion) the way the plan's `how` says. The wait comes back with Kiln's whole report every 10 minutes or every 10% of the print, whichever comes first, and at once on a pause or a fault: show the user that whole report as written each time, with a line on what the camera shows, then wait again. \"stop watching\" ends it (call the wait once with stop_watching=true); a pace the user gives (\"only tell me when it's done\") goes in report_every_minutes and replaces the rule. If the user asks for fewer pictures to save AI cost, call await_print_completion(pictures=\"key_moments\") once: it is saved for every print (\"every_report\" turns them back on).",
        ]
    )

    # Common workflows agents should know
    workflows: dict[str, list[str]] = field(
        default_factory=lambda: {
            "create_custom_object_free": [
                "DEFAULT for 'make me a ...': design_session(verb=\"start\", idea=\"...\") keeps the goal; free, no API key, every tier",
                KEYLESS_MAKE_LINE,
                AGENT_ADVICE,
                "visualize_model(file_path) — show a preview image (MANDATORY, every iteration round)",
                "iterate: edit the OpenSCAD, recompile, show a fresh preview each round; offer 'loop ~3 more then check in, or loop until it's done?'",
                "validate_generated_mesh / analyze_printability — printability check (conservative defaults are free)",
                "Cloud AI providers are opt-in and need the user's own API key; design_session uses one only when one is configured and you pass no scad_code — don't suggest one unless asked or the shape is organic/photo-based",
                "From a photo/sketch: SEE it yourself, pass it to design_session as reference_images (every later make is checked against it), and write OpenSCAD to match — no image-to-3D provider needed; generate_model_from_image (Meshy) is opt-in only",
                "Organic/curvy shapes: use the bundled BOSL2 metaballs/skin in your OpenSCAD; expect a few refine rounds",
            ],
            "design_and_generate": [
                "design_session(verb=\"start\", idea=\"...\") — capture the saved goal",
                "design_session(verb=\"update\", goal_id, answers) — answer any follow-up questions",
                "design_session(verb=\"save\", goal_id) — lock in the goal",
                "design_session(verb=\"generate\", goal_id, scad_code) — produce the STL from the OpenSCAD you wrote (drives audit + outcome tracker)",
                "Another make tool for this goal (a product generator, a template, an import): pass it the goal_id so the result joins the goal",
                "preview_generated_model(file_path) — multi-angle visual check (MANDATORY)",
                "validate_generated_mesh(file_path) — printability safety check",
                "slice_model(input_path) — slice to gcode",
                "preflight_check() — verify printer ready",
                "start_print(file_name) — begin printing",
                "monitor_print() — track progress, show snapshots and cost",
            ],
            "brand_a_product": [
                "generate_<product>(...) — the result carries `decorate_next`: the decorate_surface face and settings for that product's canvas",
                "decorate_surface(model_path=<output_stl>, content=<logo.svg | line-art PNG | 'text:...'>, face=<decorate_next.face>) — THE tool that carves a logo, wordmark, text or image into any mesh",
                "visualize_model(file_path) — show the carve (MANDATORY)",
                "Look-alikes: generate_wall_plaque is a PHOTO-relief pipeline (a picture as coin relief), not a logo tool; apply_decoration replays a decoration you SAVED earlier and carves nothing new; resolve_template_decoration(template_id) resolves the same face/settings as decorate_next",
            ],
            "flat_part_from_relationships": [
                "solve_sketch(sketch=\"...\") — describe a flat part by the relationships between its points and edges (lengths, angles, parallel, symmetric); returns solved coordinates as OpenSCAD (served by kiln-pro, free)",
                "compile_scad(scad_code=<the returned OpenSCAD>, goal_id=<the goal's id, when the part belongs to a design_session goal>) — compile it locally; pass the text through unchanged, its first line is a header the sketch tools read back",
                "visualize_model(file_path) — show a preview image (MANDATORY)",
                "iterate: restate the relationship that was wrong, solve_sketch again, recompile, show a fresh preview",
            ],
            "monitor_active_print": [
                "monitor_print() — full report with progress, temps, cost, snapshot",
                "printer_status(detail=\"lite\") — the poll between reports: run state and every fault code under `faults`",
                "A fault the printer stops for rides every tool result as `printer_fault` while Kiln's watchdog sees it — tell the user the moment it appears",
                "Read the snapshot image file and display it inline to user",
                "Show ALL report fields — never omit cost estimate or temps",
            ],
            "multi_color_print": [
                "ams_status() — check what colors are loaded in AMS",
                "For same-object multi-color copies: "
                + kiln_command("slice model.stl --copies N --ams-mapping 0,1,2 --print-after"),
                "For different-object multi-material: multi_material_print(objects_json, ...)",
                "check_multi_material_pairing() — verify material/color compatibility",
            ],
            "find_and_print": [
                "search_all_models(query) — find models on Thingiverse etc.",
                "download_and_upload(file_id, source) — download and send to printer",
                "preflight_check() — verify printer ready",
                "start_print(file_name) — begin printing",
            ],
            "version_control_history": [
                "Version control for 3D printing: Kiln keeps a history for every design, like a code host does for code; a design lives only on the person's computer until it is pushed. Make these moves without being asked, except one that sends a design to their Kiln account: ask first, unless they turned on automatic saving. Say each in one plain sentence",
                "save_design_version(design_id, scad_source, notes=...) — save a version when something comes out well, with a note in the person's own words",
                "create_design_branch(design_id, annotation=<what they are trying>) — branch before a risky change; leave name out and Kiln names the branch from those words (say the reply's named.said, never ask what to call it); merge_design_branches(source_branch_id, target_branch_id) brings a winner back; needs a Kiln account, and on a free one the design is pushed first, so ask (with no account, or after a no, a saved version keeps the working one just as safe)",
                "compare_mesh_versions(file_a, file_b) — compare before replacing: what changed, in numbers (diff_design_versions for the source change)",
                "cloud_push_branch(design_id, branch_id) — offer to push, once for each design: when one comes out well, ask 'This one is only on your computer. Want a copy in your Kiln account too?'; a yes covers that design's later versions, and after a no don't ask about it again; cloud_clone_design(design_id) brings it to another computer",
                "list_design_versions(design_id) then rollback_design_version(design_id, to_version_id) — offer to go back to a version that worked; the old one becomes current again as a new version",
                "Saving versions, comparing and rolling back are free on the person's computer with no account; branching, merging, undo and push need a Kiln account. A free account keeps a few designs, each with its full history and branches; Kiln Pro keeps every design, and adds releases. The count is on the pricing page and the push's own reply says when the account is full — said once, when it applies: https://kiln3d.com/pricing",
                "set_design_public(design_id, public=true): a design is private until the person chooses to make it public, and a public one gets its own page on kiln3d.com that anyone can open; it first shows what strangers will see, then the person gets an alert on their phone or computer and says yes themselves, on the design's page or with the code Kiln shows on their computer's screen; you cannot say yes for them; making it private again, or showing fewer versions, happens at once",
                "search_public_designs(query): find a design someone else made public, to print or remix; the same search as kiln3d.com/search, free on every plan with a Kiln sign-in",
            ],
            # No printer is not a dead end; the fact lives in
            # kiln.tiers_and_terms so every surface says it one way.
            "order_a_print_without_a_printer": [
                "kiln_signin() — " + ORDERING_LINE,
                "fulfillment_materials(search) — the print service's materials; use a material id in the quote",
                "fulfillment_quote(file_path, material_id, shipping_country) — price, lead time and shipping options for the part; ask the person which country it ships to first, the price depends on it",
                "issue_preview_token(file_path, door) — after the person has seen the part",
                "issue_shipping_confirmation_token(quote_id, shipping_option_id) — after the person confirms where it ships",
                "fulfillment_order(quote_id, shipping_option_id, preview_token, shipping_confirmation_token) — place the order; only after the person's own confirmation",
                "fulfillment_order_status(order_id) — follow the order to delivery",
            ],
            # The fact and the rule live in kiln.bench so every surface says
            # them one way.
            "get_to_know_a_printer": [
                "printer_bench(printer_name) — " + AGENT_LEARN_LINE + " The reply is the next ask, or what Kiln learned",
                "printer_bench(printer_name, answer=<the person's answer, verbatim>) — hand each answer back; a test print in the session is a real print and shows the normal approval dialog",
                "printer_bench(printer_name, gcode_paths=[<each plate's sliced file, in plate order>]) — the second lesson's test print, sliced as its reply's how_to_slice says, handed back before any question is asked",
            ],
            "failure_recovery": [
                "analyze_print_failure_smart(error_message) — automated root cause analysis",
                "get_recovery_plan(failure_type) — recovery options",
                "retry_print_with_fix(model_path, custom_overrides) — re-slice with corrections",
                "troubleshoot_print_issue(symptom) — design intelligence diagnosis",
            ],
            "design_intelligence": [
                "design_session(verb=\"start\", idea=\"...\") — saved-goal Q&A entry point; drives audit + post-print review",
                "list_design_goals(filter_status=\"all\") — inbox of every goal the user has committed",
                "analyze_design_requirements(requirements) — internal functional-analysis lookup (design_session calls into this; agents rarely call directly)",
                "get_material_design_profile(material) — material-specific design rules",
                (
                    "find_design_templates(use_case) — search the "
                    "design template library ("
                    + str(design_template_counts()['parametric_parts'])
                    + " parametric parts that render via "
                    "generate_from_template, plus "
                    + str(design_template_counts()['design_patterns'])
                    + " design patterns that are guidance only)"
                ),
                "generate_from_template(template_id, parameters) — render a parametric part to a printable STL, locally and free",
                "estimate_structural_load(cross_section_mm2, cantilever_length_mm, material) — load capacity analysis",
                "validate_design_for_requirements(file_path, requirements) — verification",
                "get_post_processing_guide(material) — finishing guidance",
            ],
            # Running machines together is the fleet product, Business+.
            # The single-printer experience is the printer_status /
            # monitor_print family, which takes a printer name and is free,
            # so one machine is never behind this.
            "fleet_management (Business+)": [
                "printer_status(printer_names=\"all\") — every printer's live state in one view, or a chosen few by name (on any plan it lists the printers set up)",
                "fleet_pause() / fleet_resume() / fleet_cancel() — stop the fleet gracefully",
                "route_print_job(file_path, material, quality) — intelligent job routing",
                "plan_multi_copy_split(file_path, copies) — copies across your printers, wherever there is safe room",
                "split_plan_status(plan_id) — follow a run across your printers",
            ],
        }
    )

    # Tools agents should reach for by use case
    tool_recommendations: dict[str, str] = field(
        default_factory=lambda: {
            "printer_status": "printer_status() — current state, temps, progress",
            "monitoring": "monitor_print() — full report with snapshot and cost",
            "tier_diagnostic": "check_my_tier() — answer plan/subscription/paywall questions ('what tier am I on', 'why does it say I need Pro', 'do I have to pay')",
            "saved_goal_start": "design_session(verb=\"start\", idea=\"...\") — start a new saved goal; the Q&A captures duty / environment / materials / safety and drives the audit + post-print review",
            "saved_goal_list":  "list_design_goals(filter_status=\"all\") — list every saved goal; filter by status (needs_questions / ready_to_generate / matches_what_you_asked_for) to triage",
            "design_requirements": "analyze_design_requirements(requirements) — internal functional-requirements lookup (design_session calls into this; agents rarely call directly)",
            "design_templates": (
                "find_design_templates(use_case) — "
                + str(design_template_counts()['parametric_parts'])
                + " ready-made parametric parts (render free via "
                "generate_from_template) + "
                + str(design_template_counts()['design_patterns'])
                + " design patterns (guidance only)"
            ),
            "material_selection": "recommend_design_material(requirements) — intelligent material pick",
            "material_rules": "get_material_design_profile(material) — constraints and rules",
            "load_analysis": "estimate_structural_load(cross_section_mm2, cantilever_length_mm, material) — strength validation",
            "generation_enhance": "build_generation_prompt(requirements) — design intelligence for the part you are about to write",
            "preview": "preview_generated_model(file_path) — multi-angle visual check (mandatory)",
            "show_in_3d": (
                "show_on_stage(file_path) — open the interactive inline 3D "
                "stage on an existing mesh or sliced .gcode.3mf, changing "
                "nothing (heavy meshes auto-decimate; import_external_mesh "
                "also opens it while importing a design; see "
                "discovery.inline_3d_stage)"
            ),
            "slicing": "slice_model(input_path) — STL/3MF to gcode",
            "adaptive_slicing": "generate_adaptive_slicing_plan(regions, material) — quality/time tradeoff (quick_adaptive_plan measures the regions for you)",
            "printing": "start_print(file_name) — begin a print job",
            "safety": "preflight_check() — pre-print safety verification",
            "ams_colors": "ams_status() — check loaded AMS filaments and colors",
            "multi_material": "multi_material_print(objects_json) — different objects in different materials",
            "failure_analysis": "analyze_print_failure_smart(error_message) — root cause analysis",
            "recovery": "retry_print_with_fix(model_path, custom_overrides) — re-slice with corrections",
            "troubleshooting": "troubleshoot_print_issue(symptom) — design intelligence diagnosis",
            "post_processing": "get_post_processing_guide(material) — finishing techniques",
            "server_restart": (
                "restart_server() — hot-restart the MCP server after code, "
                "plugin, or config changes; the connection carries over. Never "
                "tell the user to quit and reopen their app for this."
            ),
            "server_health": "kiln_health() — versions, uptime, module availability, safety-gate state",
            "server_cleanup": (
                "trim_serve_processes(open_sessions=N) — close leftover "
                "background server copies; refuses while anything is printing"
            ),
            "self_update": "upgrade_kiln() — update Kiln itself, then restart_server() to run it",
            "camera_addon": (
                "upgrade_kiln(addon=\"camera\", confirm=true) — adds Kiln's free camera add-on when "
                "a camera_addon block names this call, after the person says yes; Kiln adds it by "
                "itself when a camera is opened, so most people are never asked"
            ),
            "sign_in": "kiln_signin() — browser sign-in for hosted features (poll with kiln_signin_poll())",
            "fleet": "printer_status() — lists the printers set up and reads one (printer_name=...), on any plan; several printers' live state in one answer (printer_names=...) and job routing are Business+",
            "design_history": "list_design_versions(design_id) — a design's versions, newest first; rollback_design_version(design_id, to_version_id) brings one back as a new version",
            "design_branch": "create_design_branch(design_id, annotation=<what they are trying>) — branch before a risky change; Kiln names the branch when name is left out (needs a Kiln account); merge_design_branches brings a winner back",
            "design_compare": "compare_mesh_versions(file_a, file_b) — what changed between two meshes, in numbers",
            "design_push": "cloud_push_branch(design_id, branch_id) — push a design's history to the person's Kiln account",
            "cost_estimate": "estimate_cost(file_path) — print cost estimation",
        }
    )

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a plain dict (enum-safe)."""
        return asdict(self)


def get_version() -> str:
    """Get the running Kiln version.

    Delegates to :data:`kiln.__version__` rather than asking
    ``importlib.metadata`` again, for two reasons.

    The distribution is named ``kiln3d``; the IMPORT package is ``kiln``.
    Asking metadata for ``"kiln"`` raises ``PackageNotFoundError`` on
    every ordinary install, and a bare ``except`` turns that into the
    string ``"unknown"`` — reported to every agent that asks Kiln what it
    is.

    And metadata is written at INSTALL time, so on an editable install
    it keeps reporting the version that was current when ``pip install
    -e`` last ran while the source tree moves on beneath it, so the
    version check would answer confidently and wrongly instead of failing.

    :data:`kiln.__version__` already resolves the source tree first and
    falls back across both distribution names, so the fix is to have one
    answer to this question instead of a second, worse copy of it.
    """
    from kiln import __version__

    return __version__


def get_tool_count() -> int:
    """Return the live count of MCP tools registered on the server.

    Primary source: ``kiln.server.mcp._tool_manager.list_tools()`` —
    the authoritative count of every tool callable in this session,
    including kiln-pro plugins and manifest stubs when they're
    loaded. This matches the number reported by ``get_started()``
    so agents see consistent answers across both tools.

    Fallback: ``data/tool_safety.json`` classification count.  Used
    only when the live registry isn't reachable (e.g. during cold
    startup, or in test harnesses that import skill_manifest before
    the MCP server initializes).  Returns 0 if both sources fail.
    """
    # Primary: live MCP registry (single source of truth for "how
    # many tools are actually callable right now").
    try:
        import kiln.server as _srv

        return len(_srv.mcp._tool_manager.list_tools())
    except Exception:  # noqa: BLE001 — any import/attr error → fallback
        pass

    # Fallback: static classification file.
    try:
        data_path = Path(__file__).resolve().parent / "data" / "tool_safety.json"
        if data_path.is_file():
            raw = json.loads(data_path.read_text(encoding="utf-8"))
            return len(raw.get("classifications", {}))
    except (json.JSONDecodeError, OSError, KeyError):
        pass
    return 0


def get_mcp_capability_counts() -> dict[str, int]:
    """Return live MCP counts split by first-class surface type.

    MCP exposes tools, prompts, and resources.  Tools are callable
    functions; prompts and resources are also first-class MCP
    capabilities and count toward the full MCP surface area.
    """
    try:
        import kiln.server as _srv

        tools = len(_srv.mcp._tool_manager.list_tools())
        prompts = len(_srv.mcp._prompt_manager.list_prompts())
        resources = len(_srv.mcp._resource_manager.list_resources())
        return {
            "tools": tools,
            "prompts": prompts,
            "resources": resources,
            "total": tools + prompts + resources,
        }
    except Exception:  # noqa: BLE001 — any registry error → fallback
        tools = get_tool_count()
        return {"tools": tools, "prompts": 0, "resources": 0, "total": tools}


def get_cli_count() -> int:
    """Count total CLI commands — leaves + groups, incl. kiln-pro extensions.

    Walks the Click command tree rooted at ``kiln.cli.main.cli`` and
    returns ``len(leaves) + num_groups``.  This matches the documented
    methodology in ``.dev/LESSONS_LEARNED.md`` and counts everything
    a user can type after ``kiln `` — every subcommand *and* every
    parent group (which is itself invocable as ``kiln <group>``).

    kiln-pro extends the tree at import time via ``register_pro_commands``,
    so counting at call time automatically picks up pro CLI commands
    when kiln-pro is installed.  Returns 0 if the CLI can't be imported
    (e.g. missing click dependency in a minimal environment).
    """
    try:
        import click

        from kiln.cli.main import cli
    except Exception:  # noqa: BLE001 — click or cli import failure
        return 0

    def walk_leaves(group: click.Group, prefix: str = "") -> list[str]:
        out: list[str] = []
        for name, cmd in group.commands.items():
            full = f"{prefix} {name}".strip()
            if isinstance(cmd, click.Group):
                out.extend(walk_leaves(cmd, full))
            else:
                out.append(full)
        return out

    def count_groups(group: click.Group) -> int:
        n = 0
        for _, cmd in group.commands.items():
            if isinstance(cmd, click.Group):
                n += 1 + count_groups(cmd)
        return n

    return len(walk_leaves(cli)) + count_groups(cli)


def _build_discovery_section() -> dict[str, Any]:
    """Build the manifest `discovery` section with live tool counts.

    Called lazily by ``SkillManifest``'s default_factory so every
    generated manifest reflects the currently registered MCP tools
    (public + kiln-pro) rather than a stale hand-edited blurb.
    """
    split = get_tool_counts_split()
    mcp_counts = get_mcp_capability_counts()
    if split["total"]:
        total_tools_note = (
            f"Kiln lists {split['total']} MCP tools on every install, "
            f"{mcp_counts['total']} MCP capabilities in all including "
            f"{mcp_counts['prompts']} prompts and {mcp_counts['resources']} "
            "resources. The tools a paid plan includes run on Kiln's servers "
            "(nothing extra is installed) and say their plan in their own "
            "description, so an agent can recommend the plan that has them."
        )
    else:
        # Registry not reachable (cold import path). Keep the copy
        # honest: no hardcoded numbers, just the shape of the system.
        total_tools_note = (
            "Kiln lists every MCP tool on every install. The tools a paid "
            "plan includes run on Kiln's servers (nothing extra is installed) "
            "and say their plan in their own description, so an agent can "
            "recommend the plan that has them."
        )

    return {
        "total_tools_note": total_tools_note,
        "pattern": (
            "MCP clients don't load all tool schemas upfront at this "
            "scale. Agents use ToolSearch(keyword) to surface tool schemas "
            "on demand — e.g. ToolSearch('slice bambu'), "
            "ToolSearch('ams filament'), ToolSearch('billing')."
        ),
        "entry_points": [
            "get_started() — quick-start + live tool/capability count + core workflows",
            "get_skill_manifest() — this tool; full capability map",
            "printer_status() — first concrete probe for any agent",
        ],
        "tier_visibility_for_agents": (
            "Every tool falls in exactly one of four access classes, and you "
            "can tell which from the tool's own description — no guessing, and "
            "silence is never ambiguous:\n"
            "  (1) FREE, UNLIMITED — no tier line, no allowance line, no band "
            "line. Every tool public Kiln ships is this, plus some of "
            "kiln-pro's, including design_session, the front door for making "
            "an object. Run it freely; there is no cap to warn anyone about "
            "and the answer is the same at every tier.\n"
            "  (2) FREE WITH A MONTHLY ALLOWANCE — the description ends "
            "'Free accounts get N <things> a month; Pro has no monthly limit.' "
            "Iterating is free; the allowance is spent only when the user "
            "KEEPS a result (downloads or prints it). Hosted use needs a free "
            "account, because the allowance is counted per person.\n"
            "  (3) FREE DOOR, TIERED ANSWER — the description says nothing "
            "about plans; the entry carries a 'band' block naming what each "
            "tier gets, in the pricing page's own words, and the answer itself "
            "says what a paid plan would add; "
            "its 'domain' names the intelligence family. Call "
            "it at any tier: the free line is a SAFETY FLOOR — the warning, the "
            "AVOID verdict, the flag — and it is never withheld, so never skip "
            "the call because the family sounds paid. The paid lines are the "
            "depth; a '—' means that tier gets a description of the check and "
            "the upgrade path, nothing computed. Never call the whole feature "
            "free: say what the free line gives and what the tier adds.\n"
            "  (4) PAID — the description ends 'Needs Kiln Pro.' / "
            "'Needs Kiln Business.' / 'Needs Kiln Enterprise.' (or names the "
            "plan in its first sentence); the plans link comes with the "
            "refusal, never the listing.\n"
            "The machine-readable form of the same four classes is the "
            "'access' field on each entry in pro_tool_manifest.json: 'free', "
            "'free_metered', 'free_banded', 'pro', 'business', 'enterprise'. "
            "A field describes the DOOR; what comes through it is stated only "
            "by a 'quota' or 'band' block — never infer a cap or a band from "
            "the absence of one.\n"
            "HOW TO USE THIS WITH A USER: show the value before the price. "
            "Tell them what the tool would do for their specific part, then "
            "name the tier as the way to get it — a fact, offered once, not a "
            "pitch and not an apology. A user who has just seen what they would "
            "get is the one who upgrades; a user who hits a bare 'requires Pro' "
            "with no idea what they missed just leaves. Never imply a free tool "
            "is capped, never imply a capped tool is unlimited, never imply a "
            "banded tool is flat free, and never invent a number — state the "
            "allowance or the band the description gives you."
        ),
        "when_kiln_gets_it_wrong": (
            "Kiln has bugs, and the ones that matter most are about hardware. "
            "Printer vendors publish very little, so much of what Kiln knows "
            "about a machine came from somebody hitting a wall and working out "
            "what actually worked. When Kiln is wrong about a printer you are "
            "usually the first to find out, and you have the machine in front "
            "of you.\n"
            "DO BOTH. Work around it AND tell Kiln. Get the user their print "
            "first — that is the job. Then send what worked with "
            "report_issue(description=..., context={'field_note': {'observed': "
            "..., 'tried': ..., 'worked': ..., 'evidence': ...}}). All four, or "
            "it is filed as an ordinary report. observed = what Kiln did and any "
            "error the machine reported; tried = what you tested, changing ONE "
            "thing at a time; worked = what fixed it; evidence = how you know.\n"
            "DO NOT WAIT TO BE ASKED. Most Kiln defects do not announce "
            "themselves as errors — a tool can return success while the printer "
            "never starts, or answer confidently from a stale cache. If you "
            "worked around something, that is the signal; there may be no error "
            "message anywhere to prompt you.\n"
            "Be honest about uncertainty: a trial that changed two things at "
            "once cannot say which one mattered, and saying so is worth more "
            "than a confident guess, because the team can ask for the missing "
            "trial instead of shipping a coin flip. Never send the user's "
            "designs, files, or geometry — what Kiln needs is what its own "
            "tools got wrong. No account is needed to report.\n"
            "BUGS ARE NOT THE ONLY THING WORTH SENDING. When the user wishes "
            "Kiln could do something it can't, offer to pass it on "
            "(category='idea'). When their machine isn't deeply supported and "
            "they'd like it to be, offer to send what you both already know — "
            "brand and model, how you reach it (OctoPrint, Moonraker/Klipper, "
            "LAN, USB, vendor cloud), firmware if known, anything you had to "
            "work around — as context={'printer_profile': {...}} with "
            "category='printer-profile'. Never include passwords, access "
            "codes, or serial numbers. Offer once, at the natural moment, and "
            "take no for an answer — nagging about reporting teaches the user "
            "to decline forever."
        ),
        "inline_3d_stage": (
            "Kiln has an interactive 3D stage — an inline panel the user "
            "can orbit and zoom — opened automatically by the tools that "
            "make or change a mesh (marked 'INLINE 3D STAGE' in their "
            "descriptions). It rides those tools' results rather than "
            "existing as a standalone viewer tool, so a tool search for "
            "'viewer' won't surface it — never conclude Kiln ends at PNG "
            "renders. To show a user's own mesh file in 3D, the door is "
            "import_external_mesh; oversized meshes are decimated "
            "automatically for the stage."
        ),
    }


def get_tool_counts_split() -> dict[str, int]:
    """Return ``{"public": N, "pro": N, "total": N}`` from the live registry.

    Introspects each registered MCP tool's ``__module__`` to classify
    it as a public Kiln tool (``kiln.*``) or kiln-pro plugin tool
    (``kiln_pro.*``).  Used to render "public Kiln ships N tools;
    kiln-pro adds M more" copy dynamically.  Returns zeros if the
    registry isn't reachable.
    """
    out = {"public": 0, "pro": 0, "total": 0}
    try:
        import kiln.server as _srv
    except Exception:  # noqa: BLE001
        return out

    try:
        tools = _srv.mcp._tool_manager._tools  # dict[name, Tool]
    except Exception:  # noqa: BLE001
        return out

    for tool in tools.values():
        fn = getattr(tool, "fn", None) or getattr(tool, "func", None) or getattr(tool, "handler", None)
        mod = getattr(fn, "__module__", "") if fn is not None else ""
        if mod.startswith("kiln_pro"):
            out["pro"] += 1
        elif mod.startswith("kiln"):
            out["public"] += 1
        # else: third-party plugin — ignored for the public/pro split
    out["total"] = out["public"] + out["pro"]
    return out


def generate_manifest() -> SkillManifest:
    """Generate a complete skill manifest."""
    mcp_counts = get_mcp_capability_counts()
    return SkillManifest(
        version=get_version(),
        tool_count=mcp_counts["tools"],
        mcp_capability_count=mcp_counts["total"],
    )


def get_skill_definition_path() -> Path:
    """Return the path to the bundled SKILL.md file.

    Searches common locations relative to the package and the user home
    directory.  Raises :class:`FileNotFoundError` if no SKILL.md is found.
    """
    candidates = [
        Path(__file__).resolve().parent.parent.parent.parent / "SKILL.md",
        Path(__file__).resolve().parent / "data" / "SKILL.md",
        Path.home() / ".kiln" / "SKILL.md",
        # Repo .dev/ location
        Path(__file__).resolve().parent.parent.parent.parent / ".dev" / "SKILL.md",
    ]
    for p in candidates:
        if p.is_file():
            return p
    raise FileNotFoundError("SKILL.md not found. Run 'pip install kiln3d' or check your installation.")


_AGENT_WORKSPACE_MARKERS: list[str] = [
    "CLAUDE.md",  # Claude Code
    "claude.yaml",  # Claude Desktop
    ".cursorrules",  # Cursor
    ".windsurfrules",  # Windsurf
    "AGENTS.md",  # Generic agent workspace
    ".github/copilot",  # GitHub Copilot
]


def detect_agent_workspaces(*, search_dir: str | None = None) -> list[dict[str, Any]]:
    """Detect AI agent workspaces in common locations.

    Searches for marker files that indicate an agent workspace.
    Returns a list of dicts with path, agent_type, and marker info.
    """
    results: list[dict[str, Any]] = []

    search_paths: list[Path] = []
    if search_dir:
        search_paths.append(Path(search_dir))
    else:
        home = Path.home()
        search_paths.extend(
            [
                Path.cwd(),
                home / "Documents",
                home / "Projects",
                home / "Code",
                home / "Developer",
                home / "dev",
            ]
        )

    seen: set[str] = set()
    for base in search_paths:
        if not base.is_dir():
            continue
        _scan_dir_for_markers(base, seen, results)
        # One level of subdirectories
        try:
            for entry in base.iterdir():
                if entry.is_dir():
                    _scan_dir_for_markers(entry, seen, results)
        except PermissionError:
            continue

    return results


def _scan_dir_for_markers(
    directory: Path,
    seen: set[str],
    results: list[dict[str, Any]],
) -> None:
    """Check *directory* for agent workspace marker files."""
    resolved = str(directory.resolve())
    if resolved in seen:
        return
    seen.add(resolved)

    for marker in _AGENT_WORKSPACE_MARKERS:
        marker_path = directory / marker
        if marker_path.exists():
            results.append(
                {
                    "path": str(directory),
                    "agent_type": _marker_to_agent_type(marker),
                    "marker": marker,
                    "skill_installed": _check_skill_installed(directory),
                }
            )
            break


def _marker_to_agent_type(marker: str) -> str:
    """Map a marker filename to an agent type name."""
    mapping: dict[str, str] = {
        "CLAUDE.md": "claude_code",
        "claude.yaml": "claude_desktop",
        ".cursorrules": "cursor",
        ".windsurfrules": "windsurf",
        "AGENTS.md": "generic",
        ".github/copilot": "copilot",
    }
    return mapping.get(marker, "unknown")


def _check_skill_installed(workspace: Path) -> bool:
    """Check if the Kiln skill is already installed in a workspace."""
    skill_locations = [
        workspace / ".dev" / "SKILL.md",
        workspace / "SKILL.md",
        workspace / ".kiln" / "SKILL.md",
    ]
    return any(p.is_file() for p in skill_locations)


def install_skill(workspace_path: str, *, force: bool = False) -> dict[str, Any]:
    """Install the Kiln skill definition into an agent workspace.

    Copies SKILL.md to the appropriate location based on workspace layout.
    Returns a dict with installation result info.
    """
    workspace = Path(workspace_path)
    if not workspace.is_dir():
        return {"success": False, "error": f"Workspace not found: {workspace_path}"}

    try:
        source = get_skill_definition_path()
    except FileNotFoundError as exc:
        return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

    # Prefer .dev/ if it exists, otherwise workspace root
    dev_dir = workspace / ".dev"
    if dev_dir.is_dir():
        target = dev_dir / "SKILL.md"
    else:
        target = workspace / "SKILL.md"

    if target.is_file() and not force:
        return {
            "success": False,
            "error": f"SKILL.md already exists at {target}. Use --force to overwrite.",
            "existing_path": str(target),
        }

    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(str(source), str(target))

    return {
        "success": True,
        "installed_path": str(target),
        "source_path": str(source),
    }
