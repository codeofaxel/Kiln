"""Kiln CLI — agent-friendly command-line interface for 3D printers.

Provides a unified ``kiln`` command with subcommands for printer discovery,
configuration, control, and monitoring.  Every subcommand supports a
``--json`` flag for machine-parseable output suitable for agent consumption.

The ``kiln serve`` subcommand starts the MCP server (original ``kiln``
behavior).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Iterator
from datetime import datetime as _dt
from datetime import timezone as _tz
from pathlib import Path
from typing import Any, NoReturn

import click

from kiln import no_printer as _no_printer
from kiln import plain_words as _plain_words
from kiln import run_program
from kiln._pro_order_bridge import ServedRefusal as _ServedOrderRefusal
from kiln.cost_estimator import PRINTER_WATTS, USD_PER_KWH
from kiln.print_start_verdict import resolve_print_start
from kiln.printer_backends import (
    DEFAULT_SERIAL_BAUDRATE,
    NETWORK_PRINTER_TYPES,
    PRINTER_TYPE_LABELS,
    PRINTER_TYPES,
    backend_for,
    format_printer_types,
    need_where,
)
from kiln.printer_setup import CLI_REMEDY
from kiln.printers.base import PrinterError
from kiln.printers.command_verdict import CommandVerdict
from kiln.proc_alive import pid_alive
from kiln.quoted_text import fence, for_a_person
from kiln.served_answer import read_refusal

# Exception types for typed catch handlers (prefer specific over blanket Exception)
#: What an ordering command catches: the installed order service's error
#: where kiln-pro is installed, and the served order service's refusal
#: everywhere (a plain install orders through Kiln's servers).  Used only
#: in ``except`` clauses, so a tuple serves.
try:
    from kiln.fulfillment.base import FulfillmentError as _InstalledFulfillmentError
except ImportError:
    FulfillmentError: Any = _ServedOrderRefusal
else:
    FulfillmentError = (_InstalledFulfillmentError, _ServedOrderRefusal)

try:
    from kiln.generation.base import GenerationError
except ImportError:
    GenerationError = Exception  # type: ignore[misc,assignment]

from kiln.cli.auth_commands import register_auth_cli
from kiln.cli.bridge_commands import register_bridge_cli
from kiln.cli.config import (
    PrinterNameTaken,
    _normalize_host,
    _normalize_printer_type,
    load_printer_config,
    printer_is_set_up,
    remove_printer,
    save_printer,
    saved_printer_config,
    set_active_printer,
    validate_printer_config,
)
from kiln.cli.config import (
    list_printers as _list_printers,
)
from kiln.cli.consent_commands import register_consent_cli
from kiln.cli.history_commands import register_design_lock_cli
from kiln.cli.install_camera import register_install_camera_cli
from kiln.cli.install_mcp import register_install_mcp_cli
from kiln.cli.install_openscad import register_install_openscad_cli
from kiln.cli.install_step_backend import register_install_step_backend_cli
from kiln.cli.output import (
    format_action,
    format_discovered,
    format_error,
    format_files,
    format_history,
    format_job_detail,
    format_materials,
    format_order,
    format_printers,
    format_queue_summary,
    format_quote,
    format_response,
    format_status,
)
from kiln.cli.spend_caps_commands import register_spend_caps_cli
from kiln.machine_repairs import KINDS as _REPAIR_KINDS
from kiln.machine_repairs import STATUSES as _REPAIR_STATUSES
from kiln.materials import normalize_material_type
from kiln.printer_names import (
    default_printer_name,
    discovered_name,
    identifiers_of,
    name_advice,
    saved_name,
)
from kiln.routing_candidates import (
    adapter_supports_extension,
    collect_routing_candidates,
)

logger = logging.getLogger(__name__)

_MATERIAL_CHOICES: tuple[str, ...] = ("PLA", "PETG", "ABS", "TPU", "ASA", "Nylon", "PC")
# Name normalization moved to kiln.materials, and candidate building to
# kiln.routing_candidates, so the route_print_job tool can reach the same
# code without importing the CLI.  Aliased back under their original
# private names: this module's call sites and the tests that patch them are
# unchanged.  A material's slicer temperatures are the slice's own
# (kiln.slicer_material), never this module's.
_normalize_material_type = normalize_material_type
_adapter_supports_extension = adapter_supports_extension
_collect_routing_candidates = collect_routing_candidates
_SUPPORT_MODE_CHOICES: tuple[str, ...] = ("off", "auto", "minimal", "aggressive")
_INGEST_EXTENSIONS: tuple[str, ...] = (".gcode", ".gco", ".g", ".3mf")


#: Where the CLI's material came from: ``--material``, the spool Kiln
#: tracks as loaded on the printer, an environment default, or nothing.
_MATERIAL_EXPLICIT = "explicit"
_MATERIAL_TRACKED = "tracked"
_MATERIAL_ENV = "env"
_MATERIAL_DEFAULT = "default"


def _infer_default_material_with_source(ctx: click.Context) -> tuple[str, str, str | None]:
    """Infer material from tracked state/env, falling back to PLA, and say which.

    The third value is the tracked row's ``determined_by`` (who decided the
    spool's type -- a person, or the machine), ``None`` when the answer did
    not come from the tracker.
    """
    try:
        from kiln.materials import DECLARED, MaterialTracker
        from kiln.persistence import get_db

        printer_name = (ctx.obj or {}).get("printer") or "default"
        tracker = MaterialTracker(db=get_db())
        loaded = tracker.get_material(printer_name, tool_index=0)
        loaded_type = _normalize_material_type(getattr(loaded, "material_type", None))
        if loaded_type:
            determined_by = str(getattr(loaded, "determined_by", None) or DECLARED)
            return loaded_type, _MATERIAL_TRACKED, determined_by
    except Exception as exc:
        logger.debug("Material tracker lookup failed: %s", exc)

    for env_name in ("KILN_MATERIAL", "KILN_DEFAULT_MATERIAL", "KILN_FILAMENT"):
        env_val = _normalize_material_type(os.environ.get(env_name))
        if env_val:
            return env_val, _MATERIAL_ENV, None

    return "PLA", _MATERIAL_DEFAULT, None


def _infer_default_material(ctx: click.Context) -> str:
    """Infer material from tracked state/env, falling back to PLA."""
    return _infer_default_material_with_source(ctx)[0]


def _resolve_material_for_slice(ctx: click.Context, material: str | None) -> tuple[str, bool]:
    """Resolve the effective material and whether it was explicitly provided."""
    return _resolve_material_for_slice_with_source(ctx, material)[:2]


def _resolve_material_for_slice_with_source(
    ctx: click.Context, material: str | None,
) -> tuple[str, bool, str, str | None]:
    """The effective material, whether it was explicit, where it came from,
    and -- for a tracked spool -- who decided its type."""
    explicit = _normalize_material_type(material)
    if explicit:
        return explicit, True, _MATERIAL_EXPLICIT, None
    inferred, source, determined_by = _infer_default_material_with_source(ctx)
    return inferred, False, source, determined_by


def _support_statement(
    support_mode: str | None,
    material: str | None = None,
    *,
    profile: str | None = None,
    printer_id: str | None = None,
) -> dict[str, str] | None:
    """The support keys a ``--support-mode`` STATES for the slice.

    ``off``, ``minimal`` (build-plate only) and ``aggressive`` (everywhere)
    are the caller speaking, written into the profile as stated keys so
    the slice keeps them; both support the faces Kiln's own verdict counts
    as overhangs for *material* at the slice's own layer height and nozzle
    (``kiln.printability.overhang_threshold_deg``): the caller's *profile*,
    else the one Kiln slices *printer_id* with.  ``auto`` (the default)
    states nothing: the slice reads the part and decides at the one place
    every slicing door shares (:mod:`kiln.slicer_supports`), and the result
    says what it did.
    """
    from kiln.printability import overhang_threshold_deg
    from kiln.slicer_supports import SUPPORT_KEY, support_settings

    mode = (support_mode or "auto").strip().lower()
    if mode == "off":
        return {SUPPORT_KEY: "0"}
    if mode not in ("minimal", "aggressive"):
        return None
    layer_height, nozzle = _slice_layer_and_nozzle(profile, printer_id)
    threshold = overhang_threshold_deg(material, nozzle_mm=nozzle, layer_height_mm=layer_height)
    return support_settings(threshold, build_plate_only=mode == "minimal")


def _slice_layer_and_nozzle(profile: str | None, printer_id: str | None) -> tuple[float | None, float | None]:
    """``(layer height, nozzle)`` of the slice a support mode is written
    into: the caller's *profile*, else the profile Kiln slices *printer_id*
    with; ``(None, None)`` when neither can be read."""
    from kiln.slicer_supports import _first_number

    try:
        from kiln.slicer_orca import ini_to_settings
        from kiln.slicer_profiles import resolve_slicer_profile

        path = profile or (resolve_slicer_profile(printer_id) if printer_id else None)
        settings = ini_to_settings(path) if path else {}
    except Exception:  # noqa: BLE001 -- an unread profile is judged at the stated figure
        logger.debug("support mode: the slice's layer and nozzle were not read", exc_info=True)
        return None, None
    return _first_number(settings.get("layer_height")), _first_number(settings.get("nozzle_diameter"))


def _supports_said(plan: dict[str, Any], result: Any) -> tuple[str | None, str | None]:
    """``(support_style, support_reason)`` for a slice's report: the mode
    the caller stated, else what the slice decided (``result.supports``)."""
    from kiln.slicer_supports import SliceSupports

    if plan.get("support_style"):
        return plan["support_style"], plan.get("support_reason")
    supports = getattr(result, "supports", None)
    if not isinstance(supports, SliceSupports):
        return None, None
    return ("minimal" if supports.enabled else None), supports.reason


def _echo_supports(plan: dict[str, Any], result: Any) -> None:
    """One line on supports: the stated mode, or what the slice decided.
    What the slice did that changes what prints is said first, unless the
    slice's own message, printed above, already says it."""
    first = getattr(getattr(result, "supports", None), "said_first", "")
    if first and first not in (getattr(result, "message", "") or ""):
        click.echo(first)
    support_style, support_reason = _supports_said(plan, result)
    if support_style:
        note = f" ({support_reason})" if support_reason else ""
        click.echo(f"Supports: {support_style}{note}")
    elif support_reason:
        click.echo(f"Supports: none ({support_reason})")


def _echo_conversion(conversion: dict[str, Any] | None) -> None:
    """Say that a generator's file was handed on as an STL, and where the
    original still is (the record from ``kiln.format_conversion``)."""
    if conversion:
        click.echo(
            f"  Converted from {conversion['from_format'].upper()} to STL; "
            f"the original is kept at {conversion.get('original_path', 'its download folder')}"
        )


def _resolve_generation_provider(provider: str) -> GenerationProvider:  # noqa: F821
    """Resolve a generation provider by name.

    Handles openscad and meshy as direct imports, and routes all other
    providers through the registry (auto-discovers from env vars).
    Gives an actionable error when the API key is missing.  A retired
    service is refused by name first
    (:func:`kiln.generation.retired.refuse_retired`).
    """
    from kiln.generation import MeshyProvider, OpenSCADProvider
    from kiln.generation.registry import GenerationRegistry
    from kiln.generation.retired import refuse_retired

    refuse_retired(provider)
    if provider == "openscad":
        return OpenSCADProvider()
    if provider == "meshy":
        return MeshyProvider()

    registry = GenerationRegistry()
    registry.auto_discover()

    try:
        return registry.get(provider)
    except Exception as exc:
        # Give a helpful hint about which env var is needed
        hint_map = {
            "tripo3d": "KILN_TRIPO3D_API_KEY",
        }
        env_var = hint_map.get(provider)
        if env_var:
            import os

            if not os.environ.get(env_var, "").strip():
                from kiln.generation.base import GenerationError

                raise GenerationError(
                    f"Provider {provider!r} requires {env_var} to be set.",
                    code="AUTH_ERROR",
                ) from exc
        raise


def _resolve_slice_plan(
    ctx: click.Context,
    *,
    input_file: str,
    profile: str | None,
    printer_id: str | None,
    material: str | None,
    support_mode: str,
) -> dict[str, Any]:
    """Compute profile path and slicer args for a slice operation."""
    from kiln.slicer_profiles import resolve_slicer_profile

    effective_printer_id = _map_printer_hint_to_profile_id(printer_id) or _autodetect_printer_profile_id(ctx)
    effective_profile = profile
    extra_args: list[str] = []

    (
        material_key, material_is_explicit, material_source, loaded_determined_by,
    ) = _resolve_material_for_slice_with_source(ctx, material)
    statement = _support_statement(
        support_mode, material_key, profile=effective_profile, printer_id=effective_printer_id,
    )

    # The material's temperatures, melt rate and cooling are not set here:
    # the slice writes them from the material it is told (below), the same
    # resolver every slicing door uses (kiln.slicer_material).  A table of
    # its own here would slice the same --material at different
    # temperatures here and through the tools -- and set no melt rate.
    if effective_profile is None and effective_printer_id:
        try:
            effective_profile = resolve_slicer_profile(effective_printer_id, overrides=statement)
        except Exception as exc:
            logger.debug("Profile resolution failed for %s: %s", effective_printer_id, exc)
    elif statement:
        # The caller's own profile, or no printer at all: their support mode
        # is written as theirs, over whatever the file says, never as a
        # slicer flag only one slicer reads and only without a profile.
        from kiln.slicer_profiles import profile_with_overrides

        effective_profile = profile_with_overrides(effective_profile, statement, stated=True)

    # What the slicer is told to weigh the print with (kiln.slicer_filament):
    # ``--material`` or an environment default is a declaration; the spool
    # Kiln tracks as loaded is the loaded one -- and it rides with who
    # decided it (a person told Kiln, or a machine reported it), so the
    # slice's note says "as you told it" rather than crediting the printer
    # with a fact it never reported.  The PLA fallback hands nothing down,
    # and the slice resolves its own default and says so.
    declared = material_key if material_source in (_MATERIAL_EXPLICIT, _MATERIAL_ENV) else None
    loaded = material_key if material_source == _MATERIAL_TRACKED else None

    return {
        "material": material_key,
        "material_explicit": material_is_explicit,
        "material_source": material_source,
        "declared_material": declared,
        "loaded_material": loaded,
        "loaded_determined_by": loaded_determined_by,
        "printer_id": effective_printer_id,
        "profile_path": effective_profile,
        "extra_args": extra_args,
        # A stated mode is reported as given; ``auto`` is reported from the
        # slice's own answer (_supports_said), which is not known yet.
        "support_style": (support_mode or "auto").strip().lower() if statement else None,
        "support_reason": "explicit" if statement else None,
    }


def _cli_print_gate(
    input_file: str, plan: dict[str, Any], *, json_mode: bool, bypass: str | None,
) -> str:
    """The shared pre-print check, as a command that prints applies it.

    The same gate every MCP print door runs.  Returns the mesh to slice -- the
    input, or the repaired / rescaled / converted one -- and exits with the
    reason when the model must not print.

    :param bypass: How to print anyway, or ``None`` when the command has none.
    """
    from kiln.plugins.validation_pipeline_tools import gate_for_print

    gate = gate_for_print(
        input_file, printer_id=plan.get("printer_id") or "", material=plan.get("material") or "",
    )
    if gate.reason:
        hint = f" {bypass}" if bypass and gate.bypassable else ""
        click.echo(format_error(f"{gate.reason}{hint}", code=gate.code, json_mode=json_mode))
        sys.exit(1)
    return gate.path


def _said_at_the_terminal(exc: Exception) -> str:
    """A slicing refusal with its asks spelled as this terminal's flags
    (:func:`kiln.slicer.said_for`)."""
    from kiln.slicer import said_for

    return said_for(
        str(exc), confirm="run it again with --soft-nozzle-confirmed",
        map_with="run it again with a --filament-map that puts",
        experiment="run it again with --mixed-nozzle-experiment",
    )


#: ``--slicer``, the same on every command that slices.
_slicer_option = click.option(
    "--slicer", default=None, metavar="NAME",
    help=(
        "The slicer for this one: PrusaSlicer, OrcaSlicer, 'Bambu Studio', 'Creality Print', or the path of its "
        "program. Left out, your default (see kiln slicer), else Kiln picks."
    ),
)


def _slicer_or_exit(asked: str | None, *, json_mode: bool) -> str | None:
    """The slicer typed for a slice, ``None`` for none.  Exits, before
    anything else happens, when it or the person's default is not on this
    computer, or is a program someone else could change
    (:func:`kiln.slicer_choice.missing`)."""
    from kiln import slicer_choice

    asked = slicer_choice.typed(asked) if asked else None
    if (gone := slicer_choice.missing(asked)) is not None:
        click.echo(format_error(gone, code="SLICER_NOT_FOUND", json_mode=json_mode))
        sys.exit(1)
    return asked


def _slicer_check() -> dict[str, Any]:
    """The checkup's line on the slicer: which one Kiln slices with, its
    version and whose choice it is, or why there is none."""
    from kiln import slicer_choice
    from kiln.slicer import SlicerNotFoundError, find_slicer

    try:
        choice = slicer_choice.why(None, find_slicer())
    except SlicerNotFoundError as exc:
        # Nothing was being sliced here, so a default that is gone is said without it.
        said = str(exc) if slicer_choice.default() is None else slicer_choice.state()["message"]
        return {"name": "slicer", "ok": False, "detail": said}
    # A default that moved, or one Kiln could not read, is worth a look.
    beside = {"warn": True, "detail": f"{choice.status}. {choice.note}"} if choice.note else {"detail": choice.status}
    return {"name": "slicer", "ok": True, **beside}


def _tray_colors_for(adapter: Any, trays: list[int]) -> list[str]:
    """The color each printer tray id in *trays* holds, as the printer
    reports it, else plain gray (:data:`kiln.slicer.UNSTATED_COLOR`).
    Never raises."""
    from kiln.slicer import UNSTATED_COLOR

    held: dict[int, str] = {}
    try:
        from kiln.multi_material import multi_material_status

        for tray in multi_material_status(adapter).slots:
            if tray.hex6:
                held[tray.tray_id] = "#" + str(tray.hex6).lstrip("#")[:6].upper()
    except Exception:  # noqa: BLE001 -- an unread unit leaves every tray gray
        pass
    return [held.get(int(tid), UNSTATED_COLOR) for tid in trays]


def _cli_placed_slice(
    ctx: click.Context,
    input_file: str,
    *,
    plan: dict[str, Any],
    placement: str | None,
    json_mode: bool,
    starts_nothing: bool,
    slicer: Any | None = None,
    **slice_kwargs: Any,
) -> tuple[Any, dict[str, Any]]:
    """The slice tools' shared step, at the CLI (:func:`kiln.plugins.slicer_tools._placed_slice`).

    The part is placed beside what the plate still holds, sliced, and the
    sliced file checked once more -- or the command refuses with the same
    sentence the tools use, JSON and rich alike, and exits non-zero.
    Returns ``(result, placement_info)``.  No configured printer means no
    plate record, and the slice proceeds as it always did.  *slicer* lets
    the multi-color path slice its copies through the same gate.

    Each command states *starts_nothing*: true when it makes a file and
    stops, so a part on the plate record is said on the result and not
    refused on; false when the command can go on to send or start the file.
    """
    from kiln.plugins.slicer_tools import _placed_slice

    try:
        adapter = _get_adapter_from_ctx(ctx)
    except Exception:  # noqa: BLE001 — no configured printer means no plate record
        adapter = None
    result, err, info = _placed_slice(
        input_file,
        effective_printer_id=plan.get("printer_id"),
        printer_name=(ctx.obj or {}).get("printer"),
        placement=placement,
        profile_path=plan.get("profile_path"),
        adapter=adapter,
        slicer=slicer,
        starts_nothing=starts_nothing,
        **slice_kwargs,
    )
    if err is not None:
        _cli_placement_refuse(err, json_mode)
    placement_info = info["placement"]
    if isinstance(placement_info, dict):
        # The quiet start's plan and the lift floor ride the placement info
        # to the command's wrap, the way the tools' own doors carry them.
        placement_info["quiet_start"] = info.get("quiet_start")
        placement_info["lift_floor_mm"] = info.get("lift_floor_mm")
    return result, placement_info


def _cli_slots_refusal(
    adapter: Any, json_mode: bool, path: str, *, use_ams: bool | None = None, ams_mapping: str | list[int] | None = None,
    plate_number: int | None = None, material: str | None = None,
) -> None:
    """Exit with what holds a print its loaded slots cannot feed, before
    anyone is asked about it and before the file is sent.  *material* is the
    plastic the command names."""
    from kiln.server import _tool_slots_first

    if isinstance(ams_mapping, str):
        try:
            ams_mapping = [int(x) for x in ams_mapping.split(",") if x.strip()]
        except ValueError:
            return
    held = _tool_slots_first(
        adapter, path, use_ams=use_ams, ams_mapping=ams_mapping or None, material=material,
        plate_number=plate_number if plate_number != 1 else None,
    )
    if held is None:
        return
    said = " ".join(held.get("warnings") or [])
    trays = ", ".join(
        f"slot {o['slot']} is tray {o['tray_id']}" for o in {o.get("tray_id"): o for o in held.get("options") or []}.values()
        if o.get("tray_id") is not None
    )
    if trays:
        said += f" To name slots yourself, give `--ams-mapping` one tray id per color, in the file's order: {trays}."
    click.echo(format_error(said, code=str(held.get("code") or ""), json_mode=json_mode))
    sys.exit(1)


def _cli_start_refusal(
    adapter: Any, json_mode: bool, *, file_name: str | None = None, local_path: str | None = None,
) -> None:
    """The start gate every CLI door that starts a print calls first: a plate
    that still holds the last print is never started onto
    (:func:`kiln.plate_state.start_refusal`).  A file wrapped with the
    quiet-start plan for this very plate passes, and the pre-print gate
    judges it against the printer.  Refuses and exits non-zero."""
    from kiln.plate_state import start_refusal

    block = start_refusal(adapter, file_name=file_name, local_path=local_path)
    if block is not None:
        _cli_placement_refuse(block, json_mode)


def _cli_quiet_start_why(placement_info: Any) -> str:
    """Why a file for an occupied plate has no quiet start, in the verdict's
    own words, as a sentence to follow a refusal.

    Read from the start line every slice door stamps on its result
    (:func:`kiln.plugins.slicer_tools._attach_placement`), never worded
    here, so the tier is named exactly where the verdict names it -- only
    where paying would start the print.  Empty when that line does not
    refuse, or there is none.
    """
    from kiln.plugins.slicer_tools import _attach_placement

    line: dict[str, Any] = {}
    if isinstance(placement_info, dict):
        # A copy: stamping a result pops the placement info's private keys.
        _attach_placement(line, dict(placement_info))
    start = line.get("start")
    why = str(start.get("why") or "") if isinstance(start, dict) and start.get("allowed") is False else ""
    return f" {why[:1].upper()}{why[1:]}" if why else ""


def _cli_placement_refuse(err: dict[str, Any], json_mode: bool) -> None:
    detail = err.get("error") if isinstance(err.get("error"), dict) else {}
    click.echo(
        format_error(
            str(detail.get("message") or "Slicing refused"),
            code=str(detail.get("code") or "PLACEMENT_REFUSED"),
            json_mode=json_mode,
        )
    )
    sys.exit(1)


def _notify_preview_if_available(preview_path: str) -> bool:
    """Best-effort preview notification via optional env-configured hooks."""
    cmd_template = os.environ.get("KILN_PREVIEW_NOTIFY_CMD", "").strip()
    if cmd_template:

        try:
            import shlex

            safe_path = shlex.quote(preview_path)
            cmd = cmd_template.replace("{path}", safe_path)
            result = run_program.run(cmd, shell=True, capture_output=True, text=True, timeout=20)
            if result.returncode == 0:
                return True
            logger.warning("Preview notify command failed (exit %d): %s", result.returncode, (result.stderr or "").strip())
        except Exception as exc:
            logger.warning("Preview notify command failed: %s", exc)

    webhook_url = os.environ.get("KILN_PREVIEW_NOTIFY_URL", "").strip()
    if webhook_url:
        import urllib.request

        payload = json.dumps({"preview_path": preview_path}).encode("utf-8")
        request = urllib.request.Request(
            webhook_url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return 200 <= getattr(response, "status", 0) < 300
        except Exception as exc:
            logger.warning("Preview notify webhook failed: %s", exc)

    return False


def _resolve_emergency_printer_name(ctx: click.Context, printer_name: str | None = None) -> str:
    """Resolve printer identifier used for emergency latch checks: the name
    the printer meant is saved under, the one a stop is filed under."""
    from kiln.registry import printer_names

    name = "default"
    if printer_name and printer_name.strip():
        name = printer_name.strip()
    else:
        selected = (ctx.obj or {}).get("printer")
        if isinstance(selected, str) and selected.strip():
            name = selected.strip()
    return (printer_names(name) or [name])[0]


def _emergency_latch_status(printer_name: str) -> dict[str, Any] | None:
    """Best-effort emergency latch status lookup for CLI safety gates."""
    try:
        from kiln.emergency import get_emergency_coordinator

        return get_emergency_coordinator().get_latch_status(printer_name)
    except Exception as exc:
        logger.debug("Emergency status lookup failed for %s: %s", printer_name, exc)
        return None


def _emergency_block_message(printer_name: str, status: dict[str, Any]) -> str:
    blockers = status.get("critical_interlocks_pending") or []
    message = f"Emergency latch is active for printer '{printer_name}'."
    if blockers:
        message += " Critical interlocks pending: " + ", ".join(str(x) for x in blockers) + "."
    from kiln.cli_command import kiln_command

    clear = kiln_command('emergency-clear --ack-note "what you checked" --printer', printer_name)
    message += f" Resolve hazards, then clear it with `{clear}`."
    return message


# ---------------------------------------------------------------------------
# Adapter factory
# ---------------------------------------------------------------------------


class _PrinterTypeChoice(click.Choice):
    """A ``--type`` that accepts renamed spellings and shows the current ones.

    ``click.Choice`` rejects a value before any of our code sees it, so a
    plain Choice would break every script still passing ``--type serial``
    even though config.yaml and the env var both accept it.  Normalizing
    first means the alias table is honored at the parse layer too, while
    ``--help`` lists only the canonical names.
    """

    def convert(self, value, param, ctx):  # noqa: ANN001, ANN201
        return super().convert(
            _normalize_printer_type(str(value).strip().lower()), param, ctx
        )


def _make_adapter(cfg: dict[str, Any]):
    """Create a PrinterAdapter from a config dict, declared model and camera included.

    Every CLI command builds its adapter here, so the ``printer_model`` and
    the camera saved for a printer reach every ``kiln`` command the same way
    they reach the MCP tools, whatever the backend.
    """
    from kiln.printers.base import apply_declared_model, apply_external_camera

    adapter = _make_bare_adapter(cfg)
    apply_declared_model(adapter, cfg)
    apply_external_camera(adapter, cfg)
    return adapter


def _machine_identity_for_save(
    printer_type: str,
    host: str,
    *,
    api_key: str | None = None,
    access_code: str | None = None,
    serial: str | None = None,
    printer_model: str | None = None,
    adapter: Any | None = None,
):
    """The id the printer at *host* reports for itself, or ``None``.

    What every CLI door that saves a printer calls so a save under a name
    in use is judged by the machine's own id
    (:meth:`kiln.printers.base.PrinterAdapter.read_machine_identity`), not
    by its address.  *adapter* is one the door already built and tested;
    without one, an adapter is built from the arguments the save will
    carry.  Bounded (:data:`kiln.printers.base.MACHINE_IDENTITY_READ_SECONDS`)
    and never raises: a printer whose id cannot be read is saved without
    one, known by its address, and the door says so.  Bambu and Elegoo
    state their id and are not asked; a USB port names no machine.
    """
    from kiln.printers.base import read_machine_identity_bounded

    if _normalize_printer_type(printer_type) in ("bambu", "elegoo", "usb"):
        return None

    def _read():
        live = adapter
        if live is None:
            cfg: dict[str, Any] = {"type": printer_type, "host": host}
            if api_key:
                cfg["api_key"] = api_key
            if access_code:
                cfg["access_code"] = access_code
            if serial:
                cfg["serial"] = serial
            if printer_model:
                cfg["printer_model"] = printer_model
            live = _make_adapter(cfg)
        return live.read_machine_identity()

    return read_machine_identity_bounded(_read)


def _make_bare_adapter(cfg: dict[str, Any]):
    """The backend half of :func:`_make_adapter`: the adapter, no camera."""
    from kiln.printers import (
        BambuAdapter,
        CrealityAdapter,
        DuetAdapter,
        ElegooAdapter,
        MoonrakerAdapter,
        OctoPrintAdapter,
        PrusaLinkAdapter,
    )

    # Callers hand us anything from a hand-written config.yaml, so honor
    # the legacy aliases here too rather than trusting every caller to.
    ptype = _normalize_printer_type(cfg.get("type", "octoprint"))
    host = cfg.get("host", "")

    if ptype == "octoprint":
        return OctoPrintAdapter(host=host, api_key=cfg.get("api_key", ""))
    elif ptype == "moonraker":
        return MoonrakerAdapter(host=host, api_key=cfg.get("api_key") or None)
    elif ptype == "duet":
        # The machine password (M551) travels in the generic api_key slot;
        # omit it entirely so the adapter applies the firmware default.
        _password = cfg.get("api_key") or None
        return DuetAdapter(host=host, **({"password": _password} if _password else {}))
    elif ptype == "creality":
        return CrealityAdapter(
            host=host,
            api_key=cfg.get("api_key") or None,
            model=cfg.get("printer_model") or None,
        )
    elif ptype == "bambu":
        if BambuAdapter is None:
            raise click.ClickException("Bambu support requires paho-mqtt. Install it with: pip install paho-mqtt")
        return BambuAdapter(
            host=host,
            access_code=cfg.get("access_code", ""),
            serial=cfg.get("serial", ""),
            printer_model=cfg.get("printer_model") or None,
        )
    elif ptype == "elegoo":
        if ElegooAdapter is None:
            from kiln.self_update import missing_part

            raise click.ClickException(missing_part("Elegoo support", "websocket-client"))
        # save_printer writes the ID as ``mainboard_id`` (the key the MCP
        # server reads too); ``serial`` is what older configs carried.
        return ElegooAdapter(host=host, mainboard_id=cfg.get("mainboard_id") or cfg.get("serial") or "")
    elif ptype == "prusalink":
        return PrusaLinkAdapter(
            host=host,
            api_key=cfg.get("api_key") or None,
        )
    elif ptype == "usb":
        # `kiln auth --type serial` and register_printer() both store the
        # port path in `host`; `port` is the key config.yaml uses when it
        # was hand-written.  Accept either — without this branch every
        # `kiln` command refused a USB printer the server happily drove.
        from kiln.printers import SerialPrinterAdapter

        port = cfg.get("port") or host
        if not port:
            raise click.ClickException(
                "Serial printers need a port path (e.g. /dev/ttyUSB0, COM3)."
            )
        return SerialPrinterAdapter(
            port=port,
            baudrate=int(cfg.get("baudrate") or DEFAULT_SERIAL_BAUDRATE),
        )
    else:
        raise click.ClickException(
            f"Unknown printer type: {ptype!r}. "
            f"Supported: {format_printer_types()}."
        )


def _ams_flags_unsupported_message(adapter: Any) -> str:
    """Why ``--use-ams`` / ``--ams-mapping`` cannot be honored at *adapter*.

    Names what the printer DOES have — a Klipper MMU Kiln can see but not
    drive, or nothing — so the refusal is a fact about the machine, not a
    bare "unsupported".
    """
    from kiln.multi_material import multi_material_status

    mm = multi_material_status(adapter)
    base = "--use-ams and --ams-mapping are Bambu AMS instructions"
    if mm.detected:
        return (
            f"{base}, and this printer's {mm.label} is not driven by Kiln. "
            f"{mm.describe()} Drop the flags: the unit's own tool map routes "
            f"each tool change (Happy Hare: MMU_TTG_MAP)."
        )
    if mm.kind == "unknown":
        return f"{base}. {mm.describe()} Drop the flags, or check the printer connection."
    from kiln.printer_feeds import printer_feeds
    from kiln.printers.print_gate import _resolve_printer_model

    name = getattr(adapter, "name", type(adapter).__name__)
    if mm.source.endswith("no_multi_material_path"):
        seen = f"Kiln does not read a filament changer on this kind of printer connection ({name})"
    else:
        seen = f"Kiln sees no filament changer on this printer ({name})"
    feeds = printer_feeds(_resolve_printer_model(adapter), getattr(adapter, "_kiln_registered_name", None))
    if feeds.count is not None and feeds.count >= 2:
        return (
            f"{base}, and {seen}. It prints up to {feeds.count} filaments by itself, so drop the flags: "
            "a file that needs no more than that starts without them."
        )
    return (
        f"{base}, and {seen}. Drop the flags. If it prints more than one filament by itself, tell Kiln "
        "how many once, through your AI assistant (`set_nozzle_state` with `feeds`); every start from the "
        "command line then goes by it."
    )


def _saved_printer_model(printer_name: str | None) -> str | None:
    """The model saved for *printer_name* (the active printer when ``None``),
    or ``None`` when none is saved or the config cannot be read."""
    try:
        from kiln.printer_model_resolver import resolve_printer_model_for

        return resolve_printer_model_for(printer_name) or None
    except Exception:  # noqa: BLE001 -- an unreadable config leaves the generic limits
        return None


def _get_adapter_from_ctx(ctx: click.Context):
    """Resolve printer config and return an adapter instance."""
    printer_name = ctx.obj.get("printer")
    try:
        cfg = load_printer_config(printer_name)
    except ValueError as exc:
        raise click.ClickException(_plain_words.sentence(exc)) from exc

    ok, err = validate_printer_config(cfg)
    if not ok:
        ptype = cfg.get("type", "unknown")
        pname = printer_name or "(default)"
        hint = ""
        if "api_key" in (err or ""):
            hint = f"\n  Quick fix: kiln auth --name {pname} --host {cfg.get('host', 'HOST')} --type {ptype} --api-key YOUR_KEY"
        elif "access_code" in (err or "") or "serial" in (err or ""):
            hint = (
                f"\n  Quick fix: kiln auth --name {pname} --host {cfg.get('host', 'HOST')} --type bambu"
                " --access-code CODE --serial SERIAL"
            )
        elif "host" in (err or ""):
            hint = "\n  Quick fix: kiln setup"
        raise click.ClickException(f"Invalid printer config for {pname!r}: {err}{hint}")

    from kiln.cli.config import configured_printer_name
    from kiln.emergency_start import also_latched_as

    adapter = _door_adapter(cfg, configured_printer_name(printer_name))
    also_latched_as(adapter, _resolve_emergency_printer_name(ctx, printer_name))
    return adapter


#: :data:`kiln.no_printer.ASKED_TO_PRINT` for a person at a terminal: the
#: commands, in the order they are run.
_ASKED_TO_PRINT_WITH_NO_PRINTER = (
    f"{_no_printer.SET_ONE_UP_OR_MAIL_IT} For a price, run `kiln order materials` to pick a material, "
    "then `kiln order quote`. When you're ready to order, run `kiln order place`. "
    f"You {_no_printer.CHECK_THEN_PAY}"
)


def _adapter_to_print(ctx: click.Context, *, json_mode: bool):
    """:func:`_get_adapter_from_ctx` for a command the person asked to print
    with.  With no printer set up it says that nothing was sent to print and
    that a print service can make the part and mail it, then exits 1."""
    try:
        return _get_adapter_from_ctx(ctx)
    except click.ClickException:
        if printer_is_set_up():
            raise
    click.echo(format_error(_ASKED_TO_PRINT_WITH_NO_PRINTER, code=_no_printer.NO_PRINTER_CODE, json_mode=json_mode))
    if not json_mode:
        click.echo("To set up a printer, run `kiln setup`.")
    sys.exit(1)


def _door_adapter(cfg: dict[str, Any], name: str | None):
    """An adapter a command hands out to start prints on: named as the tools
    name the same printer, so every record about it (needs repair, the plastic
    and nozzle on record, the leveling schedule, an emergency stop) is read
    for it, and marked so its starts must carry a sign-off, exactly as a
    registry-issued adapter's must (:mod:`kiln.print_signoff`)."""
    from kiln.print_signoff import require_signoff
    from kiln.printers.base import name_printer_for_outcomes

    adapter = _make_adapter(cfg)
    if name:
        name_printer_for_outcomes(adapter, name)
    require_signoff(adapter)
    return adapter


def _reach_saved_printers(wanted: dict[str, str | None]) -> dict[str, str]:
    """Register saved printers in the registry a stop reaches printers
    through, the way the server registers them.  *wanted* maps each name to
    register to the saved printer it is (``None``: the active one).  A name
    already registered is left as it is; one that is not saved, or cannot be
    opened from its saved settings, is left out and comes back with why, in
    a sentence.  Each machine is opened once: two names for one printer (the
    active one and ``default``) share one connection."""
    from kiln.registry import (
        MACHINE_KEY_ATTR,
        get_printer_registry,
        mark_machine_key,
        saved_machine_key,
    )

    registry = get_printer_registry()
    left_out: dict[str, str] = {}
    for name, saved in wanted.items():
        if not name or name in registry:
            continue
        try:
            try:
                cfg = load_printer_config(saved)
            except ValueError:
                from kiln.cli.config import get_config_path, settings_unreadable

                names = _list_configured_printer_names()
                left_out[name] = (
                    f"No printer called {name!r} is saved on this computer. Saved printers: {', '.join(names)}."
                    if names else
                    f"Kiln can't read the file your printers are saved in, {get_config_path()}. Fix it in a text editor, "
                    "or save the printer again with `kiln setup`."
                    if settings_unreadable() else "Kiln found no saved printer on this computer."
                )
                continue
            usable, lacking = validate_printer_config(cfg)
            if not usable:
                left_out[name] = f"{name} can't be opened with its saved settings: {lacking}"
                continue
            ptype = _normalize_printer_type(str(cfg.get("type") or "octoprint"))
            address = str(cfg.get("port") or cfg.get("host") or "") if ptype == "usb" else str(cfg.get("host") or "")
            key = saved_machine_key(ptype, address)
            adapter = next(
                (held for held in registry.list_all().values() if key and getattr(held, MACHINE_KEY_ATTR, None) == key),
                None,
            )
            if adapter is None:
                adapter = _door_adapter(cfg, name)
                mark_machine_key(adapter, key)
            registry.register(name, adapter)
        except Exception as exc:  # noqa: BLE001 -- the stop reports the printer it could not reach
            left_out[name] = f"{name} can't be opened with its saved settings: {_plain_words.said(exc)}"
            logger.debug("saved printer %r not put in reach of the stop", name, exc_info=True)
    return left_out


def _drop_print_records() -> None:
    """A yes, and the clearance it earned, end with the command that earned
    them.  Registered on the CLI's own context, so every command closes
    over it — the one that asked, the one that rode a standing window, and
    any door added later.

    Both records are ContextVars whose stated life is one call.  The MCP
    wrapper honors that by resetting its token in a ``finally``; the CLI
    could not, because the yes is taken in one helper and has to stand for
    the rest of the command, so it leaned on the process exiting instead.
    A process that runs two commands then hands the first one's answer to
    the second: the gate reads a yes for another file, calls it a
    mismatch, and refuses a print a standing window covers — or, the other
    way, carries a clearance past the call that earned it.  Never raises:
    a cleanup that can raise is a cleanup that leaks what it was meant to
    clear.
    """
    try:
        from kiln import plate_state, print_signoff
        from kiln.print_consent import drop_consent

        drop_consent()
        print_signoff.clear()
        plate_state.note_plate_word_answer("")  # their word on the bed was this command's
    except Exception:  # noqa: BLE001 — the command is over; nothing to report to
        logger.debug("print records not dropped at command close", exc_info=True)


def cli_gate(
    tool: str,
    file_path: str,
    preview_token: str | None,
    *,
    printer_name: str | None,
    json_mode: bool,
    material: str | None = None,
    spools: dict[str, Any] | None = None,
    copies: tuple[int, int] = (1, 1),
    says: tuple[int, int] | None = None,
) -> dict[str, Any] | None:
    """The CLI's door to the one preview gate — the same verdict the MCP
    doors get, worded for a terminal, exiting on a no.

    Every CLI start path goes through this gate; a path that calls the
    adapter directly starts a print unseen.  The gate wants two facts: a
    preview on record (the
    token) and a person's yes.  A token typed on the command line is the
    first fact only — the person at the terminal is still asked for the
    second, and a shell with nobody at it gets the refusal, unless a
    standing window a person opened covers this printer.  *spools* are the
    feed and the trays the command names (``use_ams``, ``ams_mapping``,
    ``plate_number``), so the question says the color that prints.  *copies*
    is how many of the part one plate of it holds, so it says that too;
    *says* is the number it says where the slice counts them another way.
    """
    from kiln.cli.config import configured_printer_name
    from kiln.print_signoff import CODE_NOT_CONFIRMED
    from kiln.server import _preview_gate_error

    # Named as the printer handle is (_door_adapter), so the yes covers it.
    printer_name = configured_printer_name(printer_name) or printer_name
    block = _preview_gate_error(
        tool, file_path, preview_token, printer_name=printer_name, plate_number=(spools or {}).get("plate_number"),
        copies=copies,
    )
    if block is None:
        return _standing_window_after_gate(json_mode)
    refusal = block.get("error") if isinstance(block.get("error"), dict) else {}
    code = str(refusal.get("code") or CODE_NOT_CONFIRMED)
    message = str(refusal.get("message") or block)
    from kiln.experimental_print import NEEDS_A_YES_CODES

    if code in (CODE_NOT_CONFIRMED, "ALWAYS_ALLOW_LOOK_FIRST", *NEEDS_A_YES_CODES):
        # A person typing at their own terminal can be shown the print
        # (or, with a token, reminded what is on record) and asked.
        # Nobody at the terminal gets the refusal below.  See
        # kiln.cli.print_gate.  The same when always allow is on and the
        # bed has not been looked at: the person starting this print is
        # here to ask, which is better than a frame for them to judge.  And
        # an experimental print, or one the owner said to print anyway,
        # which a window never starts: the person typing the command is
        # here to say yes to this one.
        from kiln.cli.print_gate import confirm_print_at_terminal

        if confirm_print_at_terminal(
            tool=tool, file_path=file_path, printer_name=printer_name, json_mode=json_mode,
            preview_token=preview_token, material=material, spools=spools, copies=copies, says=says,
        ):
            return None
    message = message.replace(
        "pass the token as preview_token=<token>", "pass it as --preview-token <token>"
    )
    click.echo(format_error(message, code=code, json_mode=json_mode))
    sys.exit(1)


def _standing_window_after_gate(json_mode: bool) -> dict[str, Any] | None:
    """When the start just cleared rests on a standing window: the same
    block a print result carries on the MCP side, for the door's JSON —
    and, off JSON, one line saying which window, until when, and how to
    close it.  A window nobody is reminded of is a trap.  ``None`` when
    the clearance rests on anything else; never raises."""
    try:
        from kiln import consent_window_note, consent_windows, print_signoff

        cleared = print_signoff.current()
        if cleared is None or not cleared.window_id:
            return None
        w = consent_windows.get_window(cleared.window_id)
        if w is None:
            return None
        block = consent_window_note.block_for_window(w, close_hint=f"run `kiln consent revoke {w.id}`")
        if w.always:
            from kiln.print_consent import unasked_look_noted
            from kiln.server import _resolve_effective_printer_name

            look = unasked_look_noted(cleared.printer_name or _resolve_effective_printer_name(None))
            if look is not None:
                evidence = look.evidence()
                block["bed_check"] = {**evidence, "note": consent_window_note.bed_check_line(evidence)}
        if not json_mode and w.always:
            click.echo(
                f"Always allow is on for {consent_windows.describe_scope(w.scope)}: starting without asking. "
                f"Turn it off with: kiln consent revoke {w.id}"
            )
            checked = (block.get("bed_check") or {}).get("note")
            if checked:
                click.echo(checked)
        elif not json_mode:
            facts = consent_windows.describe(w)
            click.echo(
                f"Standing window {w.id} covers {facts['scope']} until {facts['until_clock']} "
                f"(opened via {facts['opened_via']}); prints inside it start without asking. "
                f"Close it early with: kiln consent revoke {w.id}"
            )
        return block
    except Exception:  # noqa: BLE001 — a reminder never blocks the print it follows
        logger.debug("standing window line not printed", exc_info=True)
        return None


def _with_window(started: dict[str, Any], window: dict[str, Any] | None) -> dict[str, Any]:
    """A start's dict with the window block on it, when there is one."""
    return {**started, "standing_window": window} if window else started


def _unwatched_start(ctx: click.Context, started: Any) -> dict[str, Any] | None:
    """The ``monitor`` block a print this command started carries, or ``None``
    when the printer did not take it: Kiln is not watching a print a
    terminal command starts, and the block says where to watch it."""
    if not getattr(started, "success", False):
        return None
    from kiln.cli.config import configured_printer_name
    from kiln.local_monitor import WEB_MONITOR_URL

    name = configured_printer_name((ctx.obj or {}).get("printer"))
    name = name if name and name != "default" else None
    arg = f"(printer_name={json.dumps(name)})" if name else "()"
    command = f"kiln --printer {shlex.quote(name)} monitor" if name else "kiln monitor"
    note = (
        "Kiln is not watching this print: its watchdog stays with prints a running Kiln starts, "
        f"and this command ends here. In an AI app, open Kiln's live monitor with `monitor_print{arg}` "
        f"(it shows the live panel and the report), start a background watch with `watch_print{arg}`, "
        f"and report the print's progress in that report's format: `await_print_completion{arg}` follows the print "
        "to the end and comes back with the whole report every 10 minutes or every 10% of the print. "
        "At a terminal, watch it with "
        f"`{command}`, or open the live monitor at {WEB_MONITOR_URL}."
    )
    return {
        "watched_by_kiln": False, "tools": ["monitor_print", "watch_print", "await_print_completion"], "printer_name": name,
        "command": command, "web": WEB_MONITOR_URL, "note": note,
    }


def _say_unwatched(monitor: dict[str, Any]) -> None:
    """Tell the person at the terminal where to watch the print the block
    from :func:`_unwatched_start` is about."""
    from kiln.cli_command import kiln_command

    name = monitor["printer_name"]
    watch = f"{kiln_command('--printer', name)} monitor" if name else kiln_command("monitor")
    click.echo(
        "Kiln is not watching this print: this command ends here and the print goes on. "
        f"To watch it from this terminal, run `{watch}`, or open the live monitor at {monitor['web']}. "
        "An AI app connected to Kiln can show Kiln's live monitor too."
    )



def _list_configured_printer_names() -> list[str]:
    """Return configured printer names in stable order."""
    names: list[str] = []
    for entry in _list_printers():
        name = str(entry.get("name", "")).strip()
        if name:
            names.append(name)
    return names


def _watch_hold_released(adapter: Any, printer_name: str, hold: tuple[Path, str, str, float]) -> bool:
    """Whether a dropped file the start step held may be offered to its
    printer again: the rule that held it, asked the way the start step asks
    it, no longer refuses; for a hold with no such rule, once the queue's
    hold time has passed.  Nothing is sent to the printer to find out."""
    from kiln import bed_leveling, loaded_plastic, nozzle_size_check, several_filaments
    from kiln.emergency_start import LATCHED_CODE
    from kiln.machine_repairs import NEEDS_REPAIR_CODE, unattended_refusal
    from kiln.scheduler import _RULE_HOLD_S

    local_path, remote_name, code, since = hold
    asks: dict[str, Any] = {
        NEEDS_REPAIR_CODE: lambda: unattended_refusal(adapter, remote_name, False),
        loaded_plastic.PLASTIC_DIFFERS_CODE: lambda: loaded_plastic.unattended_refusal(
            adapter, remote_name, str(local_path), False,
        ),
        nozzle_size_check.RECORDED_DIFFERS_CODE: lambda: nozzle_size_check.recorded_size_refusal(
            adapter, remote_name, str(local_path), False,
        ),
        bed_leveling.LEVELING_DUE_CODE: lambda: bed_leveling.unattended_refusal(adapter, False),
        several_filaments.ATTENDED_CODE: lambda: several_filaments.unattended_refusal(
            adapter, remote_name, str(local_path), False,
        ),
        LATCHED_CODE: lambda: (_emergency_latch_status(printer_name) or {}).get("latched") or None,
    }
    ask = asks.get(code)
    if ask is not None:
        try:
            return not ask()
        except Exception:  # noqa: BLE001 -- a rule that cannot be asked waits out the hold time
            pass
    return time.monotonic() - since >= _RULE_HOLD_S


def _refuse_a_watcher_over_every_printer(names: list[str], json_mode: bool) -> None:
    """Below the fleet tier, a folder watcher sends to ONE printer.

    Nothing automated moves itself from one printer to the next below Kiln
    Business (see "The queue's printer" in :mod:`kiln.printers.engagement`);
    a watcher over every printer would, starting each dropped file on
    whichever one is free.  Exits with the one-line refusal; returns when
    the watcher is allowed.
    """
    from kiln.printers.engagement import multi_machine_tier
    from kiln.tiers_and_terms import plan_offer

    if len(names) <= 1 or multi_machine_tier():
        return
    offer = plan_offer("business", "Sending dropped files to every printer")
    plan_line = (
        "Kiln Business sends them to every printer: https://kiln3d.com/pricing" if offer.sells else offer.words
    )
    click.echo(
        format_error(
            "On this plan the watcher sends files to one printer: add --printer NAME "
            f"(one of {', '.join(sorted(names))}). {plan_line}".rstrip(),
            code="ONE_PRINTER_WATCHER",
            json_mode=json_mode,
        )
    )
    sys.exit(1)


def _load_fleet_adapters(printer_filter: str | None = None) -> tuple[dict[str, Any], list[str]]:
    """Load adapters for configured printers, optionally narrowed to one printer."""
    from kiln.cli.config import configured_printer_name

    errors: list[str] = []
    adapters: dict[str, Any] = {}

    if printer_filter:
        targets = [printer_filter.strip()]
    else:
        targets = _list_configured_printer_names()

    if not targets:
        return {}, ["No configured printers found. Run 'kiln setup' or 'kiln auth' first."]

    for name in targets:
        try:
            cfg = load_printer_config(name)
            ok, err = validate_printer_config(cfg)
            if not ok:
                errors.append(f"{name}: invalid config ({err})")
                continue
            resolved = configured_printer_name(name) or name
            adapters[resolved] = _door_adapter(cfg, resolved)
        except Exception as exc:
            errors.append(f"{name}: {_plain_words.said(exc)}")
    return adapters, errors



def _route_printer_for_job(
    *,
    material: str,
    candidates: list[dict[str, Any]],
    version_id: str | None = None,
    file_path: str = "",
    adapters: dict[str, Any] | None = None,
) -> tuple[str | None, dict[str, Any] | None, str | None]:
    """Return (printer_name, routing_data, error_message).

    *version_id* is the kept design version being printed, when the door
    knows it; it is passed to the router with the candidates
    ``collect_routing_candidates`` built.  Without the router on this
    computer, :func:`_route_without_the_router` answers: *file_path* and
    *adapters* are what it sends Kiln's servers.
    """
    if not candidates:
        return None, None, "No eligible printers available for this file/material."

    try:
        from kiln.job_router import RoutingCriteria, get_job_router
    except ImportError:
        return _route_without_the_router(
            material=material, candidates=candidates, version_id=version_id,
            file_path=file_path, adapters=adapters,
        )

    try:
        router = get_job_router()
        # The version only when the installed router takes one.
        extra = (
            {"version_id": version_id}
            if version_id and "version_id" in getattr(RoutingCriteria, "__dataclass_fields__", {})
            else {}
        )
        result = router.route_job(
            RoutingCriteria(material=material, **extra),
            available_printers=candidates,
        )
        chosen = result.recommended_printer.printer_id
        return chosen, result.to_dict(), None
    except Exception as exc:
        # The router's ruling that no printer can take the job (each one's
        # reason in ``per_machine``: a hotend that cannot melt the material,
        # a plate with no room, a machine marked needs repair) is an answer,
        # not a fault: the fallback below must not route around it.
        if isinstance(getattr(exc, "per_machine", None), dict):
            return None, None, f"{_plain_words.said(exc)}. Nothing was routed."
        # Deterministic fallback: prefer lowest queue depth, then idle.
        ranked = sorted(
            candidates,
            key=lambda c: (
                int(c.get("queue_depth", 0)),
                0 if str(c.get("status", "unknown")) == "idle" else 1,
                str(c.get("printer_id", "")),
            ),
        )
        if not ranked:
            return None, None, f"Routing failed: {_plain_words.said(exc)}"
        return str(ranked[0]["printer_id"]), None, None


def _route_without_the_router(
    *,
    material: str,
    candidates: list[dict[str, Any]],
    version_id: str | None,
    file_path: str,
    adapters: dict[str, Any] | None,
) -> tuple[str | None, dict[str, Any] | None, str | None]:
    """:func:`_route_printer_for_job` on a computer without the router.

    One eligible printer is not a choice: the file goes to it.  Several are
    the fleet router's question (Kiln Business), asked of Kiln's servers
    through the same served route ``route_print_job`` takes; their plan, or
    their refusal in their own words, comes back, and a miss routes nothing.
    """
    if len(candidates) == 1:
        return str(candidates[0]["printer_id"]), None, None
    from kiln.plugins.fleet_tools import _served_route

    answer = _served_route(
        file_path, material, candidates, adapters or {},
        quality_priority=3, speed_priority=3, version_id=version_id,
    )
    routing = answer.get("routing") if answer.get("success") is True else None
    chosen = (routing or {}).get("recommended_printer") or {}
    if routing and chosen.get("printer_id"):
        return str(chosen["printer_id"]), routing, None
    return None, None, read_refusal(answer).words("Kiln's servers did not plan a route; nothing was routed.")


def _scan_ingest_directory(watch_dir: Path, seen: dict[str, float]) -> list[Path]:
    """Return newly created/updated printable files since the last scan."""
    discovered: list[Path] = []
    for entry in sorted(watch_dir.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_file():
            continue
        if entry.suffix.lower() not in _INGEST_EXTENSIONS:
            continue
        try:
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        key = str(entry.resolve())
        if seen.get(key) == mtime:
            continue
        seen[key] = mtime
        discovered.append(entry)
    return discovered


def _normalize_ingest_seen(raw_seen: Any) -> dict[str, float]:
    """Normalize persisted seen-map payload into {path: mtime}."""
    if not isinstance(raw_seen, dict):
        return {}
    seen: dict[str, float] = {}
    for key, value in raw_seen.items():
        if not isinstance(key, str):
            continue
        try:
            seen[key] = float(value)
        except (TypeError, ValueError):
            continue
    return seen


def _load_ingest_seen_state(state_path: Path) -> dict[str, float]:
    """Load persisted ingest seen-state from disk."""
    payload = _read_json_file(state_path, default={})
    return _normalize_ingest_seen(payload.get("seen"))


def _save_ingest_seen_state(state_path: Path, watch_dir: Path, seen: dict[str, float]) -> None:
    """Persist ingest seen-state to disk."""
    payload = {
        "watch_dir": str(watch_dir),
        "updated_at": time.time(),
        "seen": seen,
    }
    _write_json_file(state_path, payload)


def _filter_stable_ingest_files(
    detected: list[Path],
    *,
    seen: dict[str, float],
    min_stable_seconds: float,
) -> list[Path]:
    """Keep only files old enough to avoid ingesting partially-written files."""
    if min_stable_seconds <= 0:
        return detected

    stable: list[Path] = []
    now = time.time()
    for path in detected:
        try:
            stat = path.stat()
            age = now - stat.st_mtime
        except OSError:
            continue
        if age >= min_stable_seconds:
            stable.append(path)
            continue
        # Re-arm the file so the next scan can pick it up once stable.
        with contextlib.suppress(OSError):
            seen.pop(str(path.resolve()), None)
    return stable


def _default_ingest_service_dir() -> Path:
    """Return the base directory for ingest service metadata files."""
    override = os.environ.get("KILN_INGEST_SERVICE_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path.home() / ".kiln" / "ingest_service"


def _default_ingest_service_config_path() -> Path:
    return _default_ingest_service_dir() / "service.json"


def _default_ingest_pid_path() -> Path:
    return _default_ingest_service_dir() / "service.pid"


def _default_ingest_log_path() -> Path:
    return _default_ingest_service_dir() / "service.log"


def _default_ingest_state_path() -> Path:
    return _default_ingest_service_dir() / "watch_state.json"


def _read_json_file(path: Path, default: dict[str, Any] | None = None) -> dict[str, Any]:
    """Load JSON file content with safe defaults."""
    if not path.exists():
        return dict(default or {})
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return dict(default or {})


def _write_json_file(path: Path, data: dict[str, Any]) -> None:
    """Write JSON atomically to reduce state-file corruption risk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def _is_pid_running(pid: int) -> bool:
    """Return True when a process exists for PID.

    A check that cannot answer reads as not running: the pidfile callers
    would otherwise say "already running" forever over a stale file.  The
    shared probe never signals on Windows.
    """
    return pid_alive(pid, unknown=False)


def _read_pid_file(pid_path: Path) -> int | None:
    """Read PID from file, returning None when missing/invalid."""
    if not pid_path.exists():
        return None
    try:
        value = pid_path.read_text(encoding="utf-8").strip()
        if not value:
            return None
        return int(value)
    except Exception:
        return None


def _resolve_kiln_command() -> list[str]:
    """Resolve executable command prefix for launching Kiln subprocesses."""
    kiln_bin = shutil.which("kiln")
    if kiln_bin:
        return [kiln_bin]
    return [sys.executable, "-m", "kiln"]


def _build_ingest_watch_command(config: dict[str, Any]) -> list[str]:
    """Build command line for background ingest watch process."""
    cmd = _resolve_kiln_command() + [
        "ingest",
        "watch",
        "--dir",
        str(config["watch_dir"]),
        "--interval",
        str(config.get("interval", 2.0)),
        "--state-file",
        str(config["state_file"]),
        "--min-stable-seconds",
        str(config.get("min_stable_seconds", 2.0)),
    ]
    if bool(config.get("auto_queue", False)):
        cmd.append("--auto-queue")
    printer = str(config.get("printer", "") or "").strip()
    if printer:
        cmd.extend(["--printer", printer])
    material = str(config.get("material") or "").strip().upper()
    if material:
        cmd.extend(["--material", material])
    return cmd


def _tail_text(path: Path, max_lines: int = 30) -> str:
    """Return tail lines from a text file for diagnostics."""
    if not path.exists():
        return ""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return ""
    return "\n".join(lines[-max_lines:])


def _resolve_service_config_path(config_path: str | None) -> Path:
    """Resolve ingest service config file path."""
    if config_path:
        return Path(config_path).expanduser().resolve()
    return _default_ingest_service_config_path()


def _resolve_service_sidecar_paths(config_path: Path, config: dict[str, Any]) -> tuple[Path, Path, Path]:
    """Resolve pid/log/state paths from config with safe defaults."""
    config_dir = config_path.parent
    pid_path = Path(str(config.get("pid_file") or (config_dir / "service.pid"))).expanduser().resolve()
    log_path = Path(str(config.get("log_file") or (config_dir / "service.log"))).expanduser().resolve()
    state_path = Path(str(config.get("state_file") or (config_dir / "watch_state.json"))).expanduser().resolve()
    return pid_path, log_path, state_path


def _coerce_bool(value: Any) -> bool:
    """Interpret bool-like values from config payloads."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _map_printer_hint_to_profile_id(raw: str | None) -> str | None:
    """Map free-form printer model hints to bundled slicer profile IDs.

    Delegates to :mod:`kiln.printer_profile_ids`, the table the MCP
    server reads.  A CLI-side copy of that table would drift from it, so
    ``kiln slice`` resolves no profile for a model only one copy knows
    and ``kiln print`` then wraps generic-default gcode into a 3MF that
    assumes otherwise.
    """
    from kiln.printer_profile_ids import map_printer_hint_to_profile_id

    return map_printer_hint_to_profile_id(raw)


def _extract_model_hints(payload: dict[str, Any]) -> list[str]:
    """Extract candidate model strings from backend payloads."""
    hints: list[str] = []
    keys = ("hostname", "printer_name", "name", "model", "type")
    seen: set[str] = set()

    def _add(value: Any) -> None:
        if not isinstance(value, str):
            return
        cleaned = value.strip()
        if not cleaned:
            return
        key = cleaned.lower()
        if key in seen:
            return
        seen.add(key)
        hints.append(cleaned)

    for key in keys:
        _add(payload.get(key))

    for parent in ("printer", "device", "system"):
        obj = payload.get(parent)
        if not isinstance(obj, dict):
            continue
        for key in keys:
            _add(obj.get(key))

    return hints


def _autodetect_printer_profile_id(ctx: click.Context) -> str | None:
    """Best-effort profile auto-detection from env, config, and backend APIs."""
    aimed = ctx.obj.get("printer") if ctx.obj else None
    env_model = os.environ.get("KILN_PRINTER_MODEL")
    # ``KILN_PRINTER_MODEL`` states the DEFAULT machine's model, so when
    # ``--printer`` names another one, that machine's own config entry has
    # the better claim.  Env-first stays for an unaimed call, where the
    # variable is about the printer being asked after.
    if not aimed:
        mapped = _map_printer_hint_to_profile_id(env_model)
        if mapped:
            return mapped

    try:
        cfg = load_printer_config(aimed)
    except Exception:
        # An aimed call that can't read its target's config has no model —
        # falling back to the env var here would be the same borrow.
        return None

    for key in ("printer_id", "printer_model", "model", "profile"):
        mapped = _map_printer_hint_to_profile_id(str(cfg.get(key, "") or ""))
        if mapped:
            return mapped

    ptype = str(cfg.get("type", "")).strip().lower()
    if ptype != "prusalink":
        return None

    # Prusa Link usually exposes printer identity under /api/v1/info,
    # but older/newer builds may only provide hints via /api/version.
    try:
        adapter = _make_adapter(cfg)
        for endpoint in ("/api/v1/info", "/api/version"):
            try:
                info = adapter._get_json(endpoint)  # type: ignore[attr-defined]
            except Exception as exc:
                logger.debug("Prusa autodetect endpoint %s failed: %s", endpoint, exc)
                continue
            for hint in _extract_model_hints(info):
                mapped = _map_printer_hint_to_profile_id(hint)
                if mapped:
                    return mapped
    except Exception as exc:
        logger.debug("Prusa profile autodetection failed: %s", exc)

    return None


def _run_prusa_diagnostics(cfg: dict[str, Any]) -> dict[str, Any]:
    """Run non-destructive diagnostics for a Prusa Link printer config."""
    checks: list[dict[str, Any]] = []
    summary: dict[str, Any] = {
        "host": cfg.get("host", ""),
        "type": cfg.get("type", ""),
        "checks": checks,
        "model_hint": None,
        "profile_id": None,
        "storage_roots": {},
        "file_count": None,
        "ok": False,
    }

    if str(cfg.get("type", "")).lower() != "prusalink":
        checks.append(
            {
                "name": "backend",
                "ok": False,
                "detail": "Active printer is not type 'prusalink'.",
            }
        )
        return summary

    try:
        adapter = _make_adapter(cfg)
    except Exception as exc:
        checks.append({"name": "adapter", "ok": False, "detail": str(exc)})
        return summary

    # Basic status endpoint
    try:
        status = adapter._get_json("/api/v1/status")  # type: ignore[attr-defined]
        printer_state = (status.get("printer") or {}).get("state")
        checks.append(
            {
                "name": "api_status",
                "ok": True,
                "detail": f"/api/v1/status reachable (state={printer_state or 'unknown'})",
            }
        )
        status_ok = True
    except Exception as exc:
        checks.append({"name": "api_status", "ok": False, "detail": str(exc)})
        status_ok = False

    # Model hint from info/version endpoints
    model_hint: str | None = None
    info_ok = False
    info_endpoint: str | None = None
    last_info_error: Exception | None = None
    for endpoint in ("/api/v1/info", "/api/version"):
        try:
            payload = adapter._get_json(endpoint)  # type: ignore[attr-defined]
        except Exception as exc:
            last_info_error = exc
            continue

        info_ok = True
        info_endpoint = endpoint
        hints = _extract_model_hints(payload)
        if hints:
            model_hint = hints[0]
            for hint in hints:
                mapped = _map_printer_hint_to_profile_id(hint)
                if mapped:
                    summary["model_hint"] = hint
                    summary["profile_id"] = mapped
                    break
            else:
                summary["model_hint"] = model_hint
        if summary.get("profile_id"):
            break

    if info_ok:
        checks.append(
            {
                "name": "api_info",
                "ok": True,
                "detail": (
                    f"{info_endpoint} reachable (model='{summary.get('model_hint')}', "
                    f"profile='{summary.get('profile_id')}')"
                    if summary.get("model_hint")
                    else f"{info_endpoint} reachable (model unknown)"
                ),
            }
        )
    else:
        checks.append(
            {
                "name": "api_info",
                "ok": False,
                "detail": str(last_info_error) if last_info_error else "No model endpoint reachable",
            }
        )

    # Storage roots
    root_ok = False
    for root in ("usb", "local"):
        try:
            payload = adapter._get_json(f"/api/v1/files/{root}")  # type: ignore[attr-defined]
            children = payload.get("children", [])
            count = len(children) if isinstance(children, list) else 0
            summary["storage_roots"][root] = {"ok": True, "entries": count}
            checks.append(
                {
                    "name": f"storage_{root}",
                    "ok": True,
                    "detail": f"/api/v1/files/{root} reachable ({count} top-level entries)",
                }
            )
            root_ok = True
        except Exception as exc:
            summary["storage_roots"][root] = {"ok": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
            checks.append(
                {
                    "name": f"storage_{root}",
                    "ok": False,
                    "detail": str(exc),
                    "warn": True,
                }
            )

    # Unified list-files + path-resolution check
    try:
        files = adapter.list_files()
        summary["file_count"] = len(files)
        detail = f"{len(files)} file(s) visible via Kiln adapter"
        if files:
            sample = files[0]
            detail += f"; sample: name='{sample.name}' path='{sample.path}'"
        checks.append({"name": "adapter_files", "ok": True, "detail": detail})
    except Exception as exc:
        checks.append({"name": "adapter_files", "ok": False, "detail": str(exc)})

    summary["ok"] = status_ok and root_ok
    # api_info/model detection is advisory; not required for core connectivity.
    summary["model_detected"] = info_ok and bool(summary.get("profile_id"))
    return summary


def _run_creality_diagnostics(cfg: dict[str, Any]) -> dict[str, Any]:
    """Run non-destructive diagnostics for a Creality Moonraker config."""
    checks: list[dict[str, Any]] = []
    summary: dict[str, Any] = {
        "host": cfg.get("host", ""),
        "type": cfg.get("type", ""),
        "checks": checks,
        "ok": False,
        "resolved_url": None,
        "browser_test_url": None,
        "klippy_state": None,
        "likely_cause": None,
        "user_message": None,
        "firmware_lockdown_possible": False,
        "connection_checklist": [],
        "cfs_status": None,
        "next_steps": [],
    }

    if str(cfg.get("type", "")).strip().lower() != "creality":
        checks.append(
            {
                "name": "backend",
                "ok": False,
                "detail": "Active printer is not type 'creality'.",
            }
        )
        return summary

    from kiln.printers.creality import diagnose_creality_moonraker

    diag = diagnose_creality_moonraker(
        str(cfg.get("host", "") or ""),
        api_key=cfg.get("api_key") or None,
        model=str(cfg.get("printer_model") or ""),
    )
    diag_dict = diag.to_dict()
    summary.update(
        {
            "ok": diag.ok,
            "resolved_url": diag.resolved_url,
            "browser_test_url": diag.browser_test_url,
            "klippy_state": diag.klippy_state,
            "likely_cause": diag.likely_cause,
            "user_message": diag.user_message,
            "firmware_lockdown_possible": diag.firmware_lockdown_possible,
            "connection_checklist": diag.connection_checklist,
            "next_steps": diag.next_steps,
        }
    )
    for check in diag_dict.get("checks", []):
        checks.append(
            {
                "name": "moonraker_probe",
                "ok": bool(check.get("ok")),
                "detail": f"{check.get('url')}: {check.get('detail')}",
                "warn": bool(check.get("auth_required")),
            }
        )

    if diag.ok:
        try:
            adapter = _make_adapter({**cfg, "host": diag.resolved_url or cfg.get("host", "")})
            if hasattr(adapter, "get_cfs_status"):
                cfs = adapter.get_cfs_status()
                summary["cfs_status"] = cfs
                checks.append(
                    {
                        "name": "cfs_discovery",
                        "ok": True,
                        "warn": bool(cfs.get("hardware_unverified", True)),
                        "detail": (
                            f"detected={bool(cfs.get('detected'))}; "
                            f"slots={cfs.get('slot_count') or 'unknown'}; "
                            "active slot control hardware-unverified"
                        ),
                    }
                )
        except Exception as exc:
            logger.debug("Creality CFS discovery failed: %s", exc)
            checks.append(
                {
                    "name": "cfs_discovery",
                    "ok": True,
                    "warn": True,
                    "detail": f"CFS discovery skipped: {exc}",
                }
            )

    return summary


# ---------------------------------------------------------------------------
# CLI group
# ---------------------------------------------------------------------------


class _DidYouMeanGroup(click.Group):
    """Click group subclass that suggests close matches for mistyped commands.

    When a user (or agent) types ``kiln printer status`` instead of
    ``kiln status``, Click normally prints a bare "No such command" error.
    This subclass uses :func:`difflib.get_close_matches` to suggest the
    closest valid command, reducing friction for agents and humans alike.

    It also resolves ``{tool_count}`` in the banner docstring against
    the live MCP registry the first time ``--help`` is rendered.  The
    lookup is lazy so importing the CLI never triggers loading the
    full MCP server — the registry is only queried if someone actually
    asks for help.
    """

    def main(self, *args: Any, **kwargs: Any) -> Any:
        """Normalize stdout/stderr to UTF-8 before Click parses anything.

        Covers every way into the group, including ``cli()`` from a wrapper
        and ``--help`` answered during argument parsing.
        """
        _ensure_utf8_streams()
        if not args and kwargs.get("args") is None:
            # A home-folder path the shell left as typed (`--output=~/part.gcode`).
            from kiln.typed_paths import command_words

            if (words := command_words()) is not None:
                kwargs["args"] = words
        return super().main(*args, **kwargs)

    def invoke(self, ctx: click.Context) -> Any:
        """Run a command, keeping which file each model it wrote was made from
        (:mod:`kiln.made_from`): every terminal command passes here.

        First, a command typed by an app that asks the person before each
        thing Kiln does is refused unless it is one that runs for such an
        app (:mod:`kiln.cli.asks_first`)."""
        from kiln import made_from
        from kiln.cli.asks_first import refuse_what_the_app_would_ask_about

        refuse_what_the_app_would_ask_about(self, ctx)

        typed = [*getattr(ctx, "_protected_args", ()), *ctx.args]
        with made_from.command(typed[0] if typed else "", [part for word in typed for part in (word, word.partition("=")[2])]):
            return super().invoke(ctx)

    def format_help_text(
        self, ctx: click.Context, formatter: click.HelpFormatter
    ) -> None:
        """Render help text after substituting ``{tool_count}`` with the live count."""
        if self.help and "{tool_count}" in self.help:
            try:
                from kiln.skill_manifest import get_tool_count

                count = get_tool_count()
            except Exception:  # noqa: BLE001 — help must never crash
                count = 0
            # Fall back to a human-readable word if we couldn't reach
            # the registry (e.g. a minimal install with no server deps).
            replacement = str(count) if count else "many"
            original_help = self.help
            self.help = original_help.replace("{tool_count}", replacement)
            try:
                super().format_help_text(ctx, formatter)
            finally:
                self.help = original_help
            return
        super().format_help_text(ctx, formatter)

    def resolve_command(self, ctx: click.Context, args: list[str]) -> tuple:
        try:
            return super().resolve_command(ctx, args)
        except click.UsageError as exc:
            import difflib

            cmd_name = args[0] if args else ""
            available = self.list_commands(ctx)
            matches = difflib.get_close_matches(cmd_name, available, n=3, cutoff=0.5)

            if matches:
                suggestions = ", ".join(f"'{m}'" for m in matches)
                hint = f"\n\nDid you mean: {suggestions}?"
                # Also check if any subword matches (e.g. "printer status" → "status")
                for word in cmd_name.split():
                    word_matches = difflib.get_close_matches(
                        word, available, n=1, cutoff=0.6
                    )
                    if word_matches and word_matches[0] not in matches:
                        hint += f"\n  (Hint: try 'kiln {word_matches[0]}')"
                raise click.UsageError(_plain_words.sentence(exc) + hint) from None
            raise


@click.group(cls=_DidYouMeanGroup)
@click.option(
    "--printer",
    "-p",
    default=None,
    envvar="KILN_PRINTER",
    help="Printer name to use (overrides active printer).",
)
@click.version_option(package_name="kiln3d")
@click.pass_context
def cli(ctx: click.Context, printer: str | None) -> None:
    """Kiln — agent-friendly 3D printer control.

    \b
    🤖 AI agent? Use Kiln as an MCP server instead of CLI:
       kiln serve
       MCP provides {tool_count} tools with richer descriptions,
       structured JSON responses, and tool chaining.
       See: https://kiln3d.com/docs
    """
    # Load environment variables so API keys (KILN_MESHY_API_KEY, etc.) are
    # available to all subcommands, not just the server.
    with contextlib.suppress(ImportError):
        from dotenv import load_dotenv

        load_dotenv()  # .env in cwd
        load_dotenv(Path.home() / ".kiln" / ".env")  # ~/.kiln/.env

    ctx.ensure_object(dict)
    ctx.obj["printer"] = printer
    ctx.call_on_close(_drop_print_records)
    invoked = ctx.invoked_subcommand
    if invoked not in ("serve", "rest", "bridge"):
        # What this command shows a person is a look at this terminal, and
        # counts nowhere else; the servers show to an AI app.
        from kiln.preview_evidence import shown_at_the_terminal

        ctx.with_resource(shown_at_the_terminal())

    # Terms-of-use gate (one-time, account-aware).  Once accepted, is_current()
    # short-circuits on the local record so this never prompts again.  Onboarding,
    # identity, config, and maintenance commands run BEFORE acceptance (see
    # _TERMS_GATE_EXEMPT); everything that does substantive work gates.  Two
    # failure modes kept distinct: a terms-check INFRA error fails OPEN (never
    # block a user over a DB/network hiccup), but a user who is SHOWN the terms
    # and declines/aborts must BLOCK — so _enforce_terms_gate's own SystemExit /
    # click.Abort / KeyboardInterrupt are NOT swallowed here.
    # Help is --help only (Kiln does not alias -h to help; -h is --host on the
    # auth command).  Matching '-h' here would let `kiln <cmd> -h <host>` bypass.
    help_requested = "--help" in sys.argv[1:]
    if invoked not in _TERMS_GATE_EXEMPT and not help_requested:
        from kiln.terms import TermsCheckUnreachable, is_current

        try:
            accepted = is_current()
        except TermsCheckUnreachable as exc:
            # A signed-in install whose account could not be asked: the
            # account may well have agreed, so the command runs and the
            # question is asked again next time (kiln.terms.is_current).
            logger.debug("terms check deferred: account unreachable: %s", exc)
            accepted = True
        except Exception as exc:
            logger.debug("terms gate skipped (terms check failed): %s", exc)
            accepted = True  # fail OPEN only on a terms-check infra error
        if not accepted:
            # decline -> SystemExit(1); Ctrl-C / EOF -> click.Abort; both propagate.
            _enforce_terms_gate()

    # Kick a non-blocking PyPI update check, then soft-nag if a newer Kiln
    # is out.  Same discipline as the terms nag: stderr, interactive
    # terminals only (never in piped/agent output), and never fatal.  The
    # banner reads a cached result — the kick warms it for next time.
    try:
        from kiln.version_check import kick_background_check, update_banner_line

        kick_background_check()
        if sys.stderr.isatty() and ctx.invoked_subcommand not in ("self-update", None):
            line = update_banner_line()
            if line:
                click.echo(click.style(f"  {line}", fg="yellow"), err=True)
    except Exception as exc:
        logger.debug("Update check skipped: %s", exc)

    # Count this CLI invocation as a CLI session, and give the day's
    # counters a ride to the dashboard.  A CLI-only install never runs
    # the MCP server, so without this beat its telemetry NEVER uploads —
    # "does the CLI have users at all" stays unanswerable, which is the
    # question the surface split exists to answer.  The daemon
    # subcommands are excluded: `serve` is the MCP door (kiln.server.main
    # declares "mcp" and records its own session) and `rest` (kiln-pro)
    # is a server whose callers are not this terminal.  Both the session
    # record and the heartbeat are best-effort, daily-deduped, and
    # CI/container/test-suppressed by their own guards.
    # A dry run promises to change nothing on this computer, so it is not
    # counted either.
    if invoked not in ("serve", "rest") and "--dry-run" not in sys.argv[1:]:
        try:
            from kiln.daily_stats import record_surface_session
            from kiln.heartbeat import send_heartbeat_async

            record_surface_session()
            send_heartbeat_async()
        except Exception as exc:
            logger.debug("Surface session record skipped: %s", exc)


# Commands that must run BEFORE terms acceptance — onboarding, identity, config,
# maintenance, the accept action itself, and the long-running server daemons
# (`serve` = MCP, `rest` = REST API), which gate per tool / per request rather
# than at boot.  Starting a server is an operator/infrastructure action, not an
# end user accepting terms — the end user accepts on their OWN surface (the web
# checkout, the MCP first-run gate), so gating the daemon's boot just bricks the
# server with no human at the keyboard to consent.  Everything else (the
# substantive print/design/control commands) gates.
# Gating the identity commands would brick onboarding and is CIRCULAR for OAuth
# users: `kiln signin` is what establishes the bearer is_current() needs to
# import a web-side acceptance.  Pinned by tests in test_cli_terms_gate.py so
# this set cannot silently drift.
_TERMS_GATE_EXEMPT = frozenset({
    None,
    "setup",
    "accept-terms",
    "serve",        # MCP server daemon — gates per tool, not at boot
    "rest",         # REST API server daemon — gates per request/tier, not at boot
    "auth",         # save printer credentials (config, setup-family)
    "self-update",  # maintenance — don't gate updating Kiln
    "sharing",      # a privacy choice that sends nothing; never gate saying no
    # Stopping or pausing a printer: never held back for anything a person has
    # yet to read, and never made to wait on the account's answer.
    "emergency-stop",
    "emergency-trip",
    "cancel",
    "pause",
    # setup / diagnostics — config-wiring + read-only checks that do NO
    # substantive print/design work.  Gating these only bricks a fresh install
    # before the user can wire Kiln up; consent still happens at first real tool
    # use (the MCP first-run gate) or first substantive CLI command.
    "install-mcp",
    "uninstall-mcp",
    "install-openscad",  # installs the design engine — a dependency, not design
    "verify",       # `kiln doctor` is an alias of `verify`
    "doctor",
    # identity / account (kiln.cli.auth_commands.register_auth_cli):
    "signin",
    "signout",
    "whoami",
    "pair",
    "link",
    "login",
    "logout",
    "invite",
})


def _terms_gate_interactive() -> bool:
    """True when we can prompt the user — a real terminal on both ends."""
    try:
        return sys.stdin.isatty() and sys.stderr.isatty()
    except Exception:
        return False


def _enforce_terms_gate() -> None:
    """Block until the user has accepted the current Terms of Use.

    One-time: after acceptance ``is_current()`` is True and the caller never
    reaches here again.  Four paths:

      * ``KILN_ACCEPT_TERMS=1`` — record acceptance by configuration (the
        operator has accepted) and proceed;
      * a signed-in account whose session has lapsed — the account may already
        hold the agreement and this machine cannot ask, so say that and point
        at ``kiln signin`` (exit 1) rather than make the person agree twice;
      * interactive terminal — show the summary and confirm (decline -> exit 1);
      * non-interactive without the flag — exit 1 with the fix, so CI / scripts
        fail loudly with the escape hatch instead of silently running unaccepted.
    """
    from kiln.cli_command import kiln_command
    from kiln.terms import (
        LAPSED_SIGNIN_FOLLOWUP,
        lapsed_account_signin,
        prompt_acceptance,
        record_acceptance,
    )

    if (os.environ.get("KILN_ACCEPT_TERMS") or "").strip().lower() in ("1", "true", "yes"):
        record_acceptance(method="env")
        return

    # Checked before any prompt, interactive or not: with the account's answer
    # out of reach, the Terms shown here would be the wrong ask either way.
    lapsed = lapsed_account_signin()
    if lapsed:
        click.echo(
            click.style(
                f"  {lapsed}\n"
                f"  Run '{kiln_command('signin')}' once. "
                + LAPSED_SIGNIN_FOLLOWUP.format(where="here afterwards"),
                fg="yellow",
            ),
            err=True,
        )
        raise SystemExit(1)

    if _terms_gate_interactive():
        if prompt_acceptance(method="cli"):
            return
        click.echo("  You must accept the terms of use to use Kiln.", err=True)
        raise SystemExit(1)

    click.echo(
        click.style(
            "  Terms of use not yet accepted. Run 'kiln accept-terms' once "
            "(or set KILN_ACCEPT_TERMS=1 for unattended use).\n"
            "  Full terms: https://kiln3d.com/terms",
            fg="yellow",
        ),
        err=True,
    )
    raise SystemExit(1)


@cli.command("accept-terms")
@click.option("--yes", "-y", is_flag=True, help="Accept non-interactively (scripts / CI).")
@click.option(
    "--if-needed", is_flag=True,
    help="Say so and stop when already accepted; otherwise ask the person at "
         "this terminal, and never accept on their behalf.",
)
def accept_terms(yes: bool, if_needed: bool) -> None:
    """Review and accept Kiln's Terms of Use (one-time).

    Account-aware: when you're signed in or licensed, acceptance is mirrored to
    your Kiln account so it is honored on your other devices.  For unattended
    use pass ``--yes`` or set ``KILN_ACCEPT_TERMS=1``.
    Full terms: https://kiln3d.com/terms
    """
    from kiln.terms import (
        TermsCheckUnreachable,
        is_current,
        prompt_acceptance,
        record_acceptance,
        review,
    )

    try:
        current = is_current()
    except TermsCheckUnreachable:
        # Offline with an account on disk: the gate defers, but a person who
        # asked to review or accept gets the review-or-accept they asked for.
        current = False
    if if_needed:
        if current:
            click.echo("  Kiln's terms of use: already accepted.")
            return
        if yes or not _terms_gate_interactive():
            click.echo(
                "  Kiln's terms of use need you to accept them yourself, at a terminal: "
                "run 'kiln accept-terms'.  Full terms: https://kiln3d.com/terms",
                err=True,
            )
            raise SystemExit(2)
        if not prompt_acceptance(method="cli"):
            click.echo("  Terms not accepted.", err=True)
            raise SystemExit(1)
        return

    if current:
        # Already accepted — SHOW the terms + when they were accepted, so the
        # command is a genuine review rather than a one-liner you can't inspect.
        review()
        return

    if yes or not _terms_gate_interactive():
        record_acceptance(method="cli_noninteractive")
        click.echo(
            click.style(
                "  Terms of use accepted. Full terms: https://kiln3d.com/terms",
                fg="green",
            )
        )
        return

    if not prompt_acceptance(method="cli"):
        click.echo("  Terms not accepted.", err=True)
        raise SystemExit(1)


def _ensure_utf8_streams() -> None:
    """Normalize stdout/stderr to UTF-8 when they report another encoding.

    The CLI prints non-ASCII status glyphs and box-drawing characters in
    both its help text and command output.  Windows consoles default to a
    legacy code page (cp1252 on US installs) whose codec cannot encode
    them, so ``click.echo`` raises ``UnicodeEncodeError`` and the command
    aborts before printing anything useful.

    Streams that already report UTF-8 — every normal macOS and Linux
    terminal — are left untouched, so this is a no-op outside the
    legacy-code-page case it exists to fix.

    Streams without ``reconfigure`` (a wrapper, a bare ``StringIO``, a
    replaced ``sys.stdout``) are left alone rather than re-wrapped: this
    helper must never be the thing that breaks output.  ``errors`` is set
    to ``replace`` at the same time, so a glyph that still cannot be
    encoded degrades to ``?`` instead of a traceback.  Never raises.
    """
    for stream in (sys.stdout, sys.stderr):
        encoding = getattr(stream, "encoding", None)
        if encoding and encoding.lower().replace("-", "") == "utf8":
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        with contextlib.suppress(Exception):
            reconfigure(encoding="utf-8", errors="replace")


# ---------------------------------------------------------------------------
# self-update  (distinct from `upgrade`, which manages the Pro subscription)
# ---------------------------------------------------------------------------


@cli.command(name="self-update")
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation prompt.")
@click.option("--dry-run", is_flag=True, help="Print the upgrade command without running it.")
def self_update(yes: bool, dry_run: bool) -> None:
    """Update the Kiln software to the latest published version.

    Runs the update the way this copy was installed (Kiln's installer, pipx
    or pip), then restarts Kiln's bridge on this computer onto it unless
    something is printing.  Kiln never updates itself automatically — this is
    the explicit path for when you want it done for you.  (To change your
    subscription tier, use ``kiln upgrade`` instead.)
    """

    from kiln import __version__ as current
    from kiln.self_update import managed_message, managed_update_command
    from kiln.version_check import latest_version

    managed = managed_update_command()
    if managed:
        click.echo(managed_message(managed))
        raise SystemExit(1)

    latest = latest_version()
    if latest:
        click.echo(f"Installed: {current}    Latest on PyPI: {latest}")
        if latest == current:
            click.echo("You're already on the latest version.")
    else:
        click.echo(f"Installed: {current}    (couldn't reach PyPI to check the latest)")

    from kiln.cli_command import shell_line
    from kiln.self_update import (
        added_here,
        install_kind,
        left_behind,
        put_back_argvs,
        start,
        update_argvs,
        update_line,
    )

    kind = install_kind()
    added = added_here(kind)
    argvs = update_argvs(kind=kind, parts=added.parts)
    if not argvs:
        click.echo(f"This computer has nothing Kiln can update itself with. Update it with: {update_line()}")
        raise SystemExit(1)
    cmd = argvs[0]
    printable = shell_line(cmd)
    if dry_run:
        click.echo(f"Would run: {printable}")
        return
    if not yes and not click.confirm(f"Run '{printable}'?", default=True):
        click.echo("Cancelled.")
        return
    code = start(run_program.call, cmd)
    if code != 0 and added.parts:
        cmd = argvs[-1]
        click.echo(f"That didn't work. Trying: {shell_line(cmd)}")
        code = start(run_program.call, cmd)
    if code != 0:
        for cmd in put_back_argvs(argvs, kind):
            code = start(run_program.call, cmd)
            if code == 0:
                break
    if code == 0:
        lost = left_behind(cmd, added)
        if lost:
            click.echo(lost)
        _restart_bridge_after_update()
    raise SystemExit(code)


def _restart_bridge_after_update() -> None:
    """Restart Kiln's bridge on this computer onto the Kiln just installed,
    unless something is printing, and say what happened."""
    from kiln import update_restart
    from kiln.cli_command import kiln_command
    from kiln.version_check import installed_version

    outcome = update_restart.restart_bridge(installed_version() or "", strict=False)
    if outcome == update_restart.RESTARTED:
        click.echo("Kiln's bridge on this computer restarted onto the new version.")
    elif outcome == update_restart.WAITING:
        click.echo(
            "Something is printing, so Kiln's bridge on this computer stays on the older "
            "version for now. It restarts onto the new one the next time Kiln starts in "
            f"your AI app with nothing printing, or run `{kiln_command('bridge restart')}` once the "
            "print is done."
        )
    elif outcome == update_restart.FAILED:
        click.echo(
            "Kiln's bridge on this computer didn't restart, so it's still on the older "
            f"version. Restart it once with `{kiln_command('bridge restart')}`."
        )


# ---------------------------------------------------------------------------
# sharing  (the anonymous usage report and print-outcome sharing, one choice)
# ---------------------------------------------------------------------------


@cli.group()
def sharing() -> None:
    """Turn sharing on or off: anonymous print results, a daily usage report and, while signed in, each printer's cleaned status report."""


def _sharing_status_lines() -> list[str]:
    from kiln.sharing_consent import ASK, COMMUNITY_ENV, TELEMETRY_ENV, resolve, setting, stored_answer

    answer = stored_answer()
    said = {True: "on", False: "off", None: "not answered yet"}[answer]
    lines = [f"Your answer: {said}"]
    for env, what in ((COMMUNITY_ENV, "Print results"), (TELEMETRY_ENV, "Daily usage report")):
        state = "on" if resolve(env) else "off"
        value = setting(env)
        why = ""
        if value in ("false", "0", "no", "off"):
            why = f" ({env}={value} is set, which overrides your answer)"
        elif value == ASK and answer is None:
            why = " (waits for your yes)"
        lines.append(f"{what}: {state}{why}")
    return lines


def _sharing_state_now() -> tuple[str, bool]:
    """``(sentence, whether anything is shared)``: sharing on this computer as
    it is, whoever or whatever decided it."""
    from kiln.sharing_consent import COMMUNITY_ENV, TELEMETRY_ENV, resolve

    results, daily = resolve(COMMUNITY_ENV), resolve(TELEMETRY_ENV)
    if results == daily:
        return f"Sharing is {'on' if results else 'off'} now on this computer.", results
    return (
        f"Sharing is partly on now on this computer: print results are {'on' if results else 'off'} and the daily "
        f"usage report is {'on' if daily else 'off'}."
    ), True


def _sharing_confirmable() -> bool:
    """A person is at this terminal to confirm, not a program running Kiln."""
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except Exception:  # noqa: BLE001
        return False


@sharing.command(name="on")
def sharing_on() -> None:
    """Share anonymous print results, a daily usage report and, while signed in, each printer's cleaned status report (asks you to confirm)."""
    from kiln.sharing_consent import COMMUNITY_ENV, TELEMETRY_ENV, record_answer, resolve
    from kiln.sharing_nudge import WHAT_IS_SHARED

    # Turning sharing on is the person's consent, so it is confirmed at a
    # terminal they are sitting at.  An agent running this through its own
    # shell has no one to confirm and is refused; an operator who wants it on
    # for every machine sets KILN_TELEMETRY / KILN_COMMUNITY_OPT_IN instead.
    if not _sharing_confirmable():
        click.echo(
            "Turning sharing on needs you to confirm, so run this yourself in a "
            "terminal.  Nothing was changed.",
            err=True,
        )
        raise SystemExit(1)
    state, shares = _sharing_state_now()
    click.echo(state)
    click.echo(WHAT_IS_SHARED)
    if shares:
        # On already: a no turns it off, so it takes a typed answer.
        yes = click.confirm("Share all of this? A no turns sharing off.", default=None)
    else:
        yes = click.confirm("Turn sharing on?", default=False)
    if not yes and not shares:
        click.echo("Sharing stays off. Nothing was changed.")
        return
    record_answer(yes, via="cli-confirmed" if yes else "cli")
    if not yes:
        click.echo("Sharing is off.")
    elif all(resolve(env) for env in (COMMUNITY_ENV, TELEMETRY_ENV)):
        click.echo("Sharing is on. Thank you: this helps Kiln get every print right.")
    else:
        click.echo("Your yes is kept, but a setting on this computer keeps some of it off:")
    for line in _sharing_status_lines():
        click.echo(f"  {line}")


@sharing.command(name="off")
def sharing_off() -> None:
    """Share nothing on your own."""
    from kiln.sharing_consent import record_answer

    record_answer(False, via="cli")
    click.echo("Sharing is off.")
    for line in _sharing_status_lines():
        click.echo(f"  {line}")


@sharing.command(name="history")
@click.argument("where", type=click.Choice(["account", "computer"]), required=False)
def sharing_history(where: str | None) -> None:
    """Where your print history is kept: in your Kiln account, or on this computer only."""
    from kiln import print_keeping

    said = print_keeping.SAID_AT_THIS_COMPUTER
    if where is None:
        read = print_keeping.refresh_account_choice(fresh=True)
        click.echo(said[read or print_keeping.account_choice()])
        if read is None:
            click.echo(f"  {print_keeping.LAST_SEEN}")
        return
    answer = print_keeping.set_account_choice(where)
    if answer.get("status") == "error":
        click.echo(f"Nothing was changed: {read_refusal(answer).words()}", err=True)
        raise SystemExit(1)
    click.echo(said[where])


@sharing.group(name="team-printers")
def sharing_team_printers() -> None:
    """Your team's printers: prints of the team's designs on them are kept when its owner says so."""


def _team_printer_refusal(answer: dict[str, Any]) -> None:
    said = answer.get("detail") if isinstance(answer.get("detail"), str) else read_refusal(answer).words()
    click.echo(f"Nothing was changed: {said}", err=True)
    raise SystemExit(1)


def _saved_printer(ctx: click.Context, printer: str | None) -> tuple[Any, str | None]:
    """The saved printer *printer* (or ``--printer``, or the active one)
    names, as an adapter, with the name it is saved under here."""
    aimed = printer or ((ctx.obj or {}).get("printer") if ctx else None)
    try:
        cfg = load_printer_config(aimed)
    except ValueError as exc:
        raise click.ClickException(_plain_words.sentence(exc)) from exc
    return _make_adapter(cfg), cfg.get("name")


@sharing_team_printers.command(name="list")
@click.option("--team", default=None, help="The team, by name, when you are on more than one.")
def sharing_team_printers_list(team: str | None) -> None:
    """Show the printers on your teams' lists, and which of them are set up here."""
    from kiln import print_keeping

    answer = print_keeping.team_printer_listing(team)
    if answer.get("status") == "error":
        _team_printer_refusal(answer)
    for found in answer["teams"]:
        rule = "keeps its prints on them" if found["required"] else "doesn't require its prints kept"
        click.echo(f"{found['name'] or found['org_id']} ({rule}):")
        if not found["printers"]:
            click.echo("  No printers yet. Add one from the computer it's set up on: "
                       "kiln sharing team-printers add <printer>")
        for p in found["printers"]:
            called = p["label"] or p["model"] or p["id"]
            extra = [p["model"]] if p["model"] and p["model"] != called else []
            if p["known_by"] == "address":
                extra.append("known by its address")
            if p.get("here"):
                extra.append(f"set up here as {p['here']}")
            click.echo(f"  {called}" + (f" ({'; '.join(extra)})" if extra else "") + f"  [{p['id']}]")


@sharing_team_printers.command(name="add")
@click.argument("printer", required=False)
@click.option("--team", default=None, help="The team, by name, when you are on more than one.")
@click.option("--label", default=None, help="The name the team sees, instead of the printer's name here.")
@click.pass_context
def sharing_team_printers_add(ctx: click.Context, printer: str | None, team: str | None, label: str | None) -> None:
    """Put a printer set up on this computer on your team's list. Any member of the team can."""
    from kiln import print_keeping

    adapter, name = _saved_printer(ctx, printer)
    answer = print_keeping.add_team_printer(adapter, name, team=team, label=label)
    if answer.get("status") == "error":
        _team_printer_refusal(answer)
    click.echo(answer["summary"])


@sharing_team_printers.command(name="remove")
@click.argument("which")
@click.option("--team", default=None, help="The team, by name, when you are on more than one.")
def sharing_team_printers_remove(which: str, team: str | None) -> None:
    """Take a printer off your team's list, by the name it shows or its id. The team's owner only."""
    from kiln import print_keeping

    answer = print_keeping.remove_team_printer(which, team=team)
    if answer.get("status") == "error":
        _team_printer_refusal(answer)
    click.echo(answer["summary"])


@sharing.group(name="routines")
def sharing_routines() -> None:
    """Share your printer's own routines from your print files (off until you say yes)."""


@sharing_routines.command(name="on")
def sharing_routines_on() -> None:
    """Share your printer's own routines from your print files (asks you to confirm)."""
    from kiln.sharing_consent import record_routines_answer
    from kiln.sharing_nudge import ROUTINES_SHARE, routines_question
    from kiln.sliced_routines import kept_printer_name

    # The person's consent, so it is confirmed at a terminal they are sitting
    # at; a program running Kiln has no one to confirm and is refused.
    if not _sharing_confirmable():
        click.echo(
            "Sharing your printer's routines needs you to confirm, so run this yourself in a "
            "terminal.  Nothing was changed.",
            err=True,
        )
        raise SystemExit(1)
    question = routines_question(kept_printer_name() or "printer")
    click.echo(question["title"])
    click.echo(question["body"])
    click.echo(question["privacy"])
    if not click.confirm(ROUTINES_SHARE + "?", default=False):
        click.echo("Left as it was.")
        return
    record_routines_answer(True, via="cli-confirmed")
    click.echo("Your printer's routines will be shared. Thank you.")


@sharing_routines.command(name="off")
def sharing_routines_off() -> None:
    """Never share your printer's routines."""
    from kiln.sharing_consent import record_routines_answer

    record_routines_answer(False, via="cli")
    click.echo("Your printer's routines stay on this computer, and Kiln won't ask again.")


@sharing.command(name="status")
def sharing_status() -> None:
    """Show what this install shares, and why."""
    for line in _sharing_status_lines():
        click.echo(line)


# ---------------------------------------------------------------------------
# discover
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--timeout", "-t", default=5.0, help="Scan duration in seconds.")
@click.option(
    "--subnet",
    "-s",
    default=None,
    help="Subnet to scan (e.g. '192.168.1'). Auto-detected if omitted.",
)
@click.option(
    "--method",
    "-m",
    "methods",
    multiple=True,
    type=click.Choice(["mdns", "ssdp", "http_probe", "lan_port"]),
    help="Search(es) to run (repeatable). Default: all of them.",
)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def discover(timeout: float, subnet: str | None, methods: tuple, json_mode: bool) -> None:
    """Scan the local network for 3D printers.

    Every search runs by default and results are deduplicated by
    host+port.  Use --method to run only some.  A scan that finds
    nothing says what each search did.
    """
    from kiln.cli.discovery import discover_printers
    from kiln.cli_command import kiln_command
    from kiln.discovery import nothing_found

    method_list = list(methods) if methods else None  # None = use defaults
    searches: list[dict[str, Any]] = []

    try:
        found = discover_printers(
            timeout=timeout,
            subnet=subnet,
            methods=method_list,
            report=searches,
        )
    except OSError as exc:
        click.echo(
            format_error(
                f"Network discovery failed: {_plain_words.said(exc)}. Check network connectivity and try 'kiln discover --method http_probe'.",
                code="DISCOVERY_ERROR",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Network discovery failed: {_plain_words.said(exc)}. Check network connectivity and try 'kiln discover --method http_probe'.",
                code="DISCOVERY_ERROR",
                json_mode=json_mode,
            )
        )
        sys.exit(1)

    click.echo(format_discovered([p.to_dict() for p in found], json_mode=json_mode))

    if not json_mode and not found:
        told = nothing_found(searches)
        click.echo("")
        for line in told["searched"]:
            click.echo(f"  {line}")
        click.echo(
            "\nA printer can still be added by its address: read it off the printer's own screen, "
            f"then run '{kiln_command('auth')}' with it."
        )


# ---------------------------------------------------------------------------
# auth
# ---------------------------------------------------------------------------


def _kept_where_not_stated(
    name: str, host: str | None, printer_type: str | None, serial: str | None
) -> tuple[str, str, str | None]:
    """The address, type and serial ``kiln auth`` saves: what was stated, else
    what the printer already saved under *name* has, so a new code or key is
    all a person has to give.  A serial goes with its address: with another
    address stated, it has to be stated too."""
    try:
        kept = saved_printer_config(name) if saved_name(name) else {}
    except Exception:  # noqa: BLE001 -- nothing readable is saved, so everything has to be stated
        kept = {}
    if printer_type in (None, kept.get("type")):
        serial = serial or (str(kept.get("serial") or "") or None if host in (None, kept.get("host")) else None)
        host, printer_type = host or kept.get("host"), printer_type or kept.get("type")
    missing = [flag for flag, value in (("--host", host), ("--type", printer_type)) if not value]
    if missing:
        raise click.UsageError(f"Missing {' and '.join(missing)}: a printer that is not saved yet needs both.")
    return str(host), str(printer_type), serial


@cli.command()
@click.option("--name", "-n", required=True, help="Name for this printer (e.g. 'voron').")
@click.option(
    "--host",
    "-h",
    default=None,
    help="Printer URL or IP (e.g. http://octopi.local), or the serial port "
    "path for a USB printer (e.g. /dev/ttyUSB0, COM3).  A printer already "
    "saved under --name keeps its own.",
)
@click.option(
    "--type",
    "printer_type",
    default=None,
    type=_PrinterTypeChoice(list(PRINTER_TYPES)),
    help="Printer backend type.  A printer already saved under --name keeps its own.",
)
@click.option(
    "--api-key",
    default=None,
    help="API key (OctoPrint/Moonraker/Creality/Prusa Link), or machine password (Duet).",
)
@click.option("--access-code", default=None, help="LAN access code (Bambu).")
@click.option("--serial", default=None, help="Printer serial number (Bambu) or mainboard ID (Elegoo).")
@click.option(
    "--baudrate",
    type=int,
    default=None,
    help=f"Baud rate for a USB printer (default {DEFAULT_SERIAL_BAUDRATE}; "
    "many Marlin boards are flashed for 250000).",
)
@click.option(
    "--printer-model",
    default=None,
    help="Which printer this is (e.g. 'K1 Max', 'Prusa MK4', 'P1S').  Required.",
)
@click.option(
    "--printer-make",
    default=None,
    help="Who makes the printer, for a model Kiln does not list yet (e.g. Prusa, Anycubic).",
)
@click.option(
    "--camera-snapshot-url",
    default=None,
    help="A camera you point at the bed: http(s) URL answering with one image.",
)
@click.option(
    "--camera-stream-url",
    default=None,
    help="The same camera as a live feed: MJPEG over http(s), or rtsp(s).",
)
@click.option(
    "--keep-name",
    is_flag=True,
    help="Save under --name even though it holds the printer's address or serial.",
)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def auth(
    name: str,
    host: str | None,
    printer_type: str | None,
    api_key: str | None,
    access_code: str | None,
    serial: str | None,
    baudrate: int | None,
    printer_model: str | None,
    printer_make: str | None,
    camera_snapshot_url: str | None,
    camera_stream_url: str | None,
    keep_name: bool,
    json_mode: bool,
) -> None:
    """Save printer credentials to the config file."""
    # Outside the try: the handler below reports every exception as a failed
    # save, and nothing has been written yet.
    host, printer_type, serial = _kept_where_not_stated(name, host, printer_type, serial)
    if baudrate is not None and printer_type != "usb":
        raise click.UsageError(
            "--baudrate applies to --type usb only; "
            f"{printer_type} printers are reached over the network."
        )
    # Saving replaces the printer's whole entry, so it has to carry what this
    # kind of printer needs -- one list every setup door reads.
    from kiln.printer_backends import missing_needs, needs_sentence

    gaps = missing_needs(
        printer_type, {"api_key": api_key, "access_code": access_code, "serial": serial}
    )
    if gaps:
        flags = ", ".join("--" + need.key.replace("_", "-") for need in gaps)
        raise click.UsageError(f"{needs_sentence(printer_type, gaps)} Pass it with {flags}.")
    # A new name holding the printer's address or serial goes wherever the
    # name goes; it is held before anything is saved, with a clean one offered.
    from kiln.printer_names import reserved_name_said

    reserved = None if saved_name(name) else reserved_name_said(name)
    if reserved:
        raise click.UsageError(f"{reserved} Nothing was saved.")
    advice = None if keep_name or saved_name(name) else name_advice(
        name,
        printer_model=printer_model,
        identifiers=identifiers_of(host=host, serial=serial, api_key=api_key, access_code=access_code),
    )
    if advice is not None:
        raise click.UsageError(
            f"{advice.sentence} Nothing was saved: run it again with "
            f"--name {shlex.quote(advice.suggested_name)}, or add --keep-name to keep this one."
        )
    # Every printer set up says which printer it is (kiln.printer_declaration,
    # the rule every setup door reads).  Updating a saved printer's
    # credentials need not repeat it: the save keeps the model of the same
    # machine on the same connection, and says so.
    from kiln.cli.config import _read_config_file, get_config_path
    from kiln.printer_declaration import PrinterDeclarationError, declare_printer

    has_saved_model = False
    if not printer_model:
        try:
            saved_entry = (_read_config_file(get_config_path()).get("printers") or {}).get(name) or {}
        except Exception:  # noqa: BLE001 -- no saved printer to keep a model from
            saved_entry = {}
        has_saved_model = (
            str(saved_entry.get("type") or "") == printer_type and bool(saved_entry.get("printer_model"))
        )
    if printer_model or not has_saved_model:
        try:
            printer_model = declare_printer(printer_make, printer_model, printer_type=printer_type).model_key
        except PrinterDeclarationError as exc:
            raise click.UsageError(
                f"{exc.message}  Pass it with --printer-model, and --printer-make for a printer Kiln "
                "does not list yet."
            ) from exc
    from kiln.printers.base import validate_external_camera_url

    for _label, _url in (
        ("--camera-snapshot-url", camera_snapshot_url),
        ("--camera-stream-url", camera_stream_url),
    ):
        if _url:
            try:
                validate_external_camera_url(_url, what=_label)
            except ValueError as exc:
                raise click.UsageError(_plain_words.sentence(exc)) from exc
    try:
        # The save reads the id the printer reports for itself once the
        # address answers, so a printer that moved is matched to its saved
        # entry by that id rather than replaced.
        saved = save_printer(
            name,
            printer_type,
            host,
            api_key=api_key,
            access_code=access_code,
            serial=serial,
            read_machine_identity=lambda: _machine_identity_for_save(
                printer_type, host,
                api_key=api_key, access_code=access_code, serial=serial, printer_model=printer_model,
            ),
            baudrate=baudrate,
            printer_model=printer_model,
            camera_snapshot_url=camera_snapshot_url,
            camera_stream_url=camera_stream_url,
        )
        machine_identity = saved.machine_identity
        prusa_diagnostics: dict[str, Any] | None = None
        creality_diagnostics: dict[str, Any] | None = None
        saved_host = host
        if printer_type == "prusalink":
            try:
                cfg = load_printer_config(name)
                prusa_diagnostics = _run_prusa_diagnostics(cfg)
                detected_profile = prusa_diagnostics.get("profile_id")
                if isinstance(detected_profile, str) and detected_profile:
                    # Persist detected model profile for better slicing defaults.
                    save_printer(
                        name,
                        printer_type,
                        host,
                        api_key=api_key,
                        access_code=access_code,
                        serial=serial,
                        printer_model=detected_profile,
                    )
            except Exception as exc:
                logger.debug("Prusa diagnostics after auth failed: %s", exc)
        elif printer_type == "creality":
            try:
                cfg = load_printer_config(name)
                creality_diagnostics = _run_creality_diagnostics(cfg)
                resolved_url = creality_diagnostics.get("resolved_url")
                if isinstance(resolved_url, str) and resolved_url and resolved_url != host:
                    saved_host = resolved_url
                    save_printer(
                        name,
                        printer_type,
                        saved_host,
                        api_key=api_key,
                        access_code=access_code,
                        serial=serial,
                        printer_model=printer_model,
                    )
            except Exception as exc:
                logger.debug("Creality diagnostics after auth failed: %s", exc)

        # What the printer answered to the credential just saved, and the
        # machine's other names (kiln.saved_login, the one helper every door
        # that saves a printer calls).
        from kiln import saved_login
        from kiln.printer_reach import REFUSED_ACCESS

        after = saved_login.after_save(saved, open_printer=_make_adapter, terminal=True)
        login = after.login if after is not None else None
        let_in = login is None or login.answer == saved_login.ACCEPTED

        # Does the camera answer?  Asked once, without a frame, only when the
        # printer let Kiln in and the backend's diagnostics (where it has
        # them) did not just fail: a printer that is not answering, or that
        # turned Kiln down, is not asked about its camera.
        camera_line = ""
        camera_handshake = None
        diagnostics_failed = any(
            d is not None and not d.get("ok", False) for d in (prusa_diagnostics, creality_diagnostics)
        )
        if saved.answered is not False and not diagnostics_failed and (
            let_in or camera_snapshot_url or camera_stream_url
        ):
            try:
                from kiln.camera_check import (
                    camera_setup_line,
                    describe_handshake,
                    handshake_external_camera,
                    join_camera_lines,
                )

                if printer_type == "usb":
                    # Building a USB adapter opens the port, and opening the
                    # port resets many boards; a serial port has no camera of
                    # its own, so only a camera the person supplied is asked,
                    # and it is asked directly.
                    if camera_snapshot_url or camera_stream_url:
                        from kiln.camera_addon import setup_line_for_camera
                        from kiln.printers.base import CAMERA_HANDSHAKE_ADDRESS_TIMEOUT, ExternalCamera

                        camera = ExternalCamera(snapshot_url=camera_snapshot_url, stream_url=camera_stream_url)
                        camera_handshake = handshake_external_camera(
                            camera, timeout=CAMERA_HANDSHAKE_ADDRESS_TIMEOUT
                        )
                        # Joined the way camera_setup_line joins them for every other printer.
                        camera_line = join_camera_lines(
                            describe_handshake(camera_handshake, door="cli"),
                            setup_line_for_camera(camera, door="cli"),
                        )
                else:
                    camera_handshake, camera_line = camera_setup_line(
                        _make_adapter(load_printer_config(name)), door="cli"
                    )
            except Exception as exc:  # noqa: BLE001 — the save succeeded; a camera line must not undo it
                logger.debug("camera handshake after auth skipped: %s", exc)

        data = {
            "name": name,
            "type": printer_type,
            "host": saved_host,
            "config_path": str(saved.path),
            "saved": saved.outcome,
        }
        if saved.notice:
            data["notice"] = saved.notice
        if machine_identity is not None:
            data["machine_identity"] = machine_identity.to_dict()
        if printer_model:
            data["printer_model"] = printer_model
        if prusa_diagnostics is not None:
            data["diagnostics"] = prusa_diagnostics
        if creality_diagnostics is not None:
            data["diagnostics"] = creality_diagnostics
        if camera_handshake is not None:
            data["camera_check"] = {**camera_handshake.to_dict(), "line": camera_line}
        from kiln.maker_slicer_notes import setup_line as _nozzles_setup_line

        nozzles_line = _nozzles_setup_line(printer_model or (prusa_diagnostics or {}).get("profile_id"))
        if nozzles_line:
            data["two_nozzles"] = nozzles_line
        # What adding this printer offers (kiln.printer_added).  This command takes
        # no answers, so the status question is left for a door that does.
        learn_lines: list[str] = []
        if login is not None and let_in and not _diagnostics_failed(prusa_diagnostics, creality_diagnostics):
            learn_lines = _auth_added_offer(name, data, state=login.state)
        notes = after.lines if after is not None else []
        if after is not None:
            data.update(after.fields())

        # Saved, and not usable yet: the code and the words this ends with.
        failure: tuple[str, str] | None = None
        if prusa_diagnostics is not None and not prusa_diagnostics.get("ok", False):
            failure = (
                "PRUSA_DIAGNOSTICS_FAILED",
                "Saved printer credentials, but Prusa connectivity diagnostics failed "
                f"({_failed_checks(prusa_diagnostics, 'connectivity checks')}). "
                "Run 'kiln doctor-prusa --json' for details.",
            )
        elif creality_diagnostics is not None and not creality_diagnostics.get("ok", False):
            failure = (
                "CREALITY_MOONRAKER_NOT_REACHABLE",
                "Saved printer credentials, but Creality Moonraker diagnostics failed "
                f"({_failed_checks(creality_diagnostics, 'Moonraker probe')}). "
                "Run 'kiln doctor-creality --json' for details.",
            )
        if login is not None and login.answer == saved_login.REFUSED:
            # Why comes first, whatever else is said.
            why = notes.pop(0)
            failure = (failure[0], f"{why} {failure[1]}") if failure else (REFUSED_ACCESS, why)
        if failure:
            code, message = failure
            if json_mode:
                click.echo(
                    format_response("error", data=data, error={"code": code, "message": message}, json_mode=True)
                )
            else:
                click.echo(format_error(message, code=code, json_mode=False))
                for line in (*notes, camera_line):
                    if line:
                        click.echo(line)
            sys.exit(1)

        shown = data if json_mode else {k: v for k, v in data.items() if k not in saved_login.FIELDS}
        click.echo(format_response("success", data=shown, json_mode=json_mode))
        if not json_mode:
            for line in notes:
                click.echo(line)
        if not json_mode and camera_line:
            click.echo(camera_line)
        if not json_mode:
            for line in learn_lines:
                click.echo(line)
        if not json_mode and nozzles_line:
            click.echo(nozzles_line)
        if not json_mode and prusa_diagnostics is not None:
            profile_id = prusa_diagnostics.get("profile_id")
            file_count = prusa_diagnostics.get("file_count")
            checks = prusa_diagnostics.get("checks", [])
            root_ok = any(
                c.get("name", "").startswith("storage_") and c.get("ok") for c in checks if isinstance(c, dict)
            )
            if profile_id:
                click.echo(f"Detected printer profile: {profile_id}")
            elif prusa_diagnostics.get("model_hint"):
                click.echo(f"Detected model hint: {prusa_diagnostics.get('model_hint')}")
            if file_count is not None:
                click.echo(f"Files visible through Kiln: {file_count}")
            if not root_ok:
                click.echo("Storage roots not reachable yet. Verify API key and run: kiln doctor-prusa")
            else:
                click.echo("Prusa connectivity check passed. Run: kiln doctor-prusa for full diagnostics.")
        if not json_mode and creality_diagnostics is not None:
            resolved_url = creality_diagnostics.get("resolved_url")
            browser_url = creality_diagnostics.get("browser_test_url")
            if resolved_url:
                click.echo(f"Creality Moonraker resolved: {resolved_url}")
            if browser_url:
                click.echo(f"Browser test: {browser_url}")
            cfs = creality_diagnostics.get("cfs_status")
            if isinstance(cfs, dict):
                detected = "detected" if cfs.get("detected") else "not detected"
                click.echo(
                    f"CFS discovery: {detected}; active slot control is hardware-unverified in Kiln."
                )
            click.echo("Creality connectivity check passed. Run: kiln doctor-creality for full diagnostics.")
    except PrinterNameTaken as exc:
        raise click.UsageError(_plain_words.sentence(exc)) from exc
    except OSError as exc:
        click.echo(
            format_error(
                f"Failed to save printer credentials: {_plain_words.said(exc)}. Check file permissions on ~/.kiln/",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to save printer credentials: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def status(ctx: click.Context, json_mode: bool) -> None:
    """Get printer state, temperatures, and job progress."""
    from kiln.printers.base import read_status

    try:
        adapter = _get_adapter_from_ctx(ctx)
        state, job = read_status(adapter)

        # A cool-down a stopped Kiln process left running is reported here,
        # the same as from printer_status, and never finished: a read sends
        # nothing to the printer.
        cooldown = None
        try:
            from kiln.printers.routine_ledger import describe_stranded_cooldown

            cooldown = describe_stranded_cooldown(adapter, state)
        except Exception as exc:  # noqa: BLE001 -- context beside the reading, never the reading
            logger.debug("stranded cool-down check failed: %s", exc)

        # Enrich JSON output with printer context so agents get everything in one call
        extra: dict = {}
        if cooldown:
            extra["cooldown"] = cooldown
        if json_mode:
            try:
                cfg = load_printer_config(ctx.obj.get("printer"))
                extra["printer_name"] = ctx.obj.get("printer") or "default"
                extra["printer_type"] = cfg.get("type", "unknown")
            except Exception as exc:
                logger.debug("Failed to enrich printer info: %s", exc)  # Best-effort enrichment

        # A print carrying a hardware plan: the next stop, or what goes in now.
        from kiln.hardware_stops import observe as _observe_hardware

        hardware = _observe_hardware(adapter, state, job)
        if hardware:
            extra["hardware"] = hardware
        click.echo(format_status(state.to_dict(), _job_with_learned_time(job, adapter, state), json_mode=json_mode, extra=extra))
        if cooldown and not json_mode:
            click.echo(f"  {cooldown['note']}")
        if hardware and not json_mode:
            click.echo("\n".join(_hardware_lines(hardware)))

        # Migration nag: warn if the active printer has no printer_model.
        # A missing field silently de-activates the safety stack for a
        # config written before setup asked for it.  Emit exactly once per
        # `kiln status` invocation, and only in human mode so agents don't
        # get noisy json output.
        if not json_mode:
            try:
                from kiln.cli.config import _read_config_file, get_config_path
                from kiln.cli.printer_model_prompt import (
                    check_existing_config_for_missing_model,
                    suggest_bambu_model,
                )
                raw_cfg = _read_config_file(get_config_path())
                missing = check_existing_config_for_missing_model(raw_cfg)
                if missing:
                    active_name = ctx.obj.get("printer") if ctx.obj else None
                    if active_name is None:
                        active_name = raw_cfg.get("active_printer") or "default"
                    if active_name in missing:
                        entry = (raw_cfg.get("printers") or {}).get(active_name, {})
                        suggestion = None
                        if entry.get("type") == "bambu" and entry.get("serial"):
                            suggestion = suggest_bambu_model(entry["serial"])
                        click.echo()
                        click.echo(click.style(
                            f"⚠ SAFETY GAP: Kiln doesn't know which printer '{active_name}' is",
                            fg="yellow", bold=True,
                        ))
                        click.echo(
                            "  Until it's set, Kiln can't check that prints fit "
                            "the bed or stay within safe temperatures — those "
                            "checks are skipped."
                        )
                        if suggestion:
                            click.echo(click.style(
                                f"  Suggested: kiln set-model {suggestion}",
                                fg="cyan",
                            ))
                        else:
                            click.echo(f"  {CLI_REMEDY}")
                        click.echo(
                            "  Or run `kiln setup` for the interactive flow."
                        )
            except Exception:
                pass  # migration nag is best-effort; never break status
    except click.ClickException:
        raise
    except PrinterError as exc:
        click.echo(
            format_error(
                f"Failed to get printer status: {_plain_words.said(exc)}. Verify the printer is online and credentials are correct.",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to get printer status: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


# ---------------------------------------------------------------------------
# report (standalone monitor_print equivalent)
# ---------------------------------------------------------------------------


def _job_with_learned_time(job: Any, adapter: Any, state: Any) -> dict[str, Any]:
    """*job* as a dict, with when it should really end by this printer's own
    record beside the printer's countdown (kiln.learned_print_time), and how
    long it has been going when the printer does not say (kiln.print_figures)."""
    from kiln.learned_print_time import attach_time_left
    from kiln.print_figures import fill_elapsed

    jd = job.to_dict()
    attach_time_left(jd, adapter)
    fill_elapsed(jd, adapter, state, job)
    return jd


@cli.command()
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.option("--no-snapshot", is_flag=True, help="Skip camera snapshot.")
@click.option(
    "--repeat",
    type=int,
    default=0,
    help="Repeat every N seconds (0 = once).",
)
@click.pass_context
def report(
    ctx: click.Context,
    json_mode: bool,
    no_snapshot: bool,
    repeat: int,
) -> None:
    """Print status report matching the monitor_print MCP tool format.

    Produces the same standardized output as the ``monitor_print()``
    MCP tool, but without requiring the full MCP server.
    """
    try:
        adapter = _get_adapter_from_ctx(ctx)
    except (click.ClickException, PrinterError, Exception) as exc:
        click.echo(format_error(f"Failed to connect: {_plain_words.said(exc)}", json_mode=json_mode))
        sys.exit(1)

    while True:
        try:
            from kiln.print_figures import REPLY_KEY, current_reading, faults_named, headline, report_of, unread_words
            from kiln.print_figures import comment as report_comment
            from kiln.printers.base import read_status

            state, job = read_status(adapter)
            figures = report_of(adapter, state, job)
            sd = state.to_dict()
            jd = job.to_dict()

            state_str = sd.get("state", "unknown")
            completion = jd.get("completion")
            file_name = jd.get("file_name") or "N/A"
            current_layer = jd.get("current_layer")
            total_layers = jd.get("total_layers")
            remaining_s = jd.get("print_time_left_seconds")
            from kiln.learned_print_time import attach_time_left

            unread = unread_words(state, job)
            is_current = current_reading(state)
            learned_left = attach_time_left(jd, adapter) if is_current else None
            if not is_current:
                remaining_s = None
            tool_actual = sd.get("tool_temp_actual")
            tool_target = sd.get("tool_temp_target")
            bed_actual = sd.get("bed_temp_actual")
            bed_target = sd.get("bed_temp_target")
            chamber_actual = sd.get("chamber_temp_actual")
            speed_profile = sd.get("speed_profile")
            speed_magnitude = sd.get("speed_magnitude")
            print_error = sd.get("print_error", 0)
            from kiln.printers.progress_motion import in_own_start_up

            faults = faults_named(sd)

            # Snapshot
            snapshot_line = "Skipped"
            snapshot_path: str | None = None
            camera_addon_block: dict[str, Any] | None = None
            if not no_snapshot:
                try:
                    with _camera_seen_through():
                        image_data = adapter.get_snapshot()
                    if image_data is not None:
                        import uuid as _uuid

                        snap_path = os.path.join(
                            tempfile.gettempdir(),
                            f"kiln_monitor_{_uuid.uuid4().hex[:12]}.jpg",
                        )
                        with open(snap_path, "wb") as f:
                            f.write(image_data)
                        snapshot_line = snapshot_path = snap_path
                    else:
                        snapshot_line = "No camera available"
                except Exception as snap_exc:
                    camera_addon_block = _camera_addon_block(snap_exc)
                    if camera_addon_block is not None:
                        snapshot_line = " ".join(
                            [_plain_words.said(snap_exc), *_camera_addon_steps(camera_addon_block)]
                        )
                    else:
                        snapshot_line = f"Snapshot capture failed: {_plain_words.said(snap_exc)}"

            from kiln.safety_profiles import hotter_than_made_for

            too_hot = hotter_than_made_for(sd, adapter)
            comment = report_comment(
                state_str,
                last_known=sd.get("last_known_state"),
                completion=completion,
                # A nozzle reading that carries a note is left out of the comment.
                tool_actual=None if sd.get("tool_temp_note") else tool_actual,
                tool_target=tool_target,
                bed_actual=bed_actual,
                bed_target=bed_target,
                print_error=print_error,
                pause=faults.pause or (sd.get("cancel_note") if state_str == "idle" else None),
                changing_tool=bool(sd.get("changing_tool")),
                starting_up=in_own_start_up(sd, jd),
                current_layer=current_layer,
                total_layers=total_layers,
                faults=faults.beside_the_pause,
                too_hot=bool(too_hot),
            )
            if too_hot:
                comment = f"{too_hot} {comment}".strip()
            if unread is not None:
                comment = unread if comment.startswith("Printer state:") else f"{unread} {comment}"

            if json_mode:
                data = {
                    "state": state_str,
                    "completion": completion,
                    "file_name": file_name,
                    "current_layer": current_layer,
                    "total_layers": total_layers,
                    "elapsed_seconds": figures.elapsed_seconds,
                    "remaining_seconds": remaining_s,
                    REPLY_KEY: figures.to_dict(),
                    "nozzle_actual": tool_actual,
                    "nozzle_target": tool_target,
                    "bed_actual": bed_actual,
                    "bed_target": bed_target,
                    "chamber_actual": chamber_actual,
                    "speed_profile": speed_profile,
                    "speed_magnitude": speed_magnitude,
                    "print_error": print_error,
                    "snapshot_path": snapshot_path,
                    "comment": comment,
                }
                if camera_addon_block is not None:
                    from kiln.camera_addon import RESULT_KEY

                    data[RESULT_KEY] = camera_addon_block
                click.echo(json.dumps({"status": "success", "data": data}))
            else:
                layer_str = (
                    f"{current_layer} / {total_layers}"
                    if current_layer is not None and total_layers is not None
                    else "N/A"
                )
                nozzle_str = (
                    f"{tool_actual:.0f}\u00b0C \u2192 {tool_target:.0f}\u00b0C target"
                    if tool_actual is not None and tool_target is not None
                    else (sd.get("tool_temp_note") or "N/A")
                )
                if tool_actual is not None and tool_target is not None and sd.get("tool_temp_note"):
                    nozzle_str = f"{nozzle_str} ({sd['tool_temp_note']})"
                bed_str = (
                    f"{bed_actual:.0f}\u00b0C \u2192 {bed_target:.0f}\u00b0C target"
                    if bed_actual is not None and bed_target is not None
                    else "N/A"
                )
                speed_str = (
                    f"{speed_profile} ({speed_magnitude}%)"
                    if speed_profile is not None and speed_magnitude is not None
                    else "N/A"
                )
                lines = [
                    f"Print Status \u2014 {headline(state, jd, figures)}",
                    f"- File: {file_name}",
                    f"- Layer: {layer_str}",
                    f"- Time elapsed: {figures.elapsed} | Remaining: {figures.remaining}",
                    *([f"- Kiln expects: {learned_left['said']}"] if learned_left else []),
                    f"- Nozzle: {nozzle_str}",
                    f"- Bed: {bed_str}",
                ]
                if chamber_actual is not None:
                    lines.append(f"- Chamber: {chamber_actual:.0f}\u00b0C")
                lines.extend([
                    f"- Speed: {speed_str}",
                    f"- Errors: {faults.line}",
                ])
                from kiln.notices_said import still_to_say
                from kiln.printers.base import describe_notices

                still_shown = sd.get("cancel_note") if state_str != "idle" else None
                notices = describe_notices(still_to_say(adapter, jd, sd.get("notices")))
                if notices_said := " ".join(filter(None, [notices, still_shown])):
                    lines.append(f"- Printer notices: {notices_said}")

                lines.extend([
                    f"- {figures.material_heading}: {figures.material}",
                    f"- Cost: {figures.cost}",
                ])

                lines.extend([
                    f"Camera: {snapshot_line}",
                    f"Comments: {comment}",
                ])
                click.echo("\n".join(lines))

        except PrinterError as exc:
            click.echo(format_error(f"Monitor failed: {_plain_words.said(exc)}", json_mode=json_mode))
            if repeat <= 0:
                sys.exit(1)
        except Exception as exc:
            click.echo(format_error(f"Monitor failed: {_plain_words.said(exc)}", json_mode=json_mode))
            if repeat <= 0:
                sys.exit(1)

        if repeat <= 0:
            break
        try:
            time.sleep(repeat)
        except KeyboardInterrupt:
            break


# ---------------------------------------------------------------------------
# files
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def files(ctx: click.Context, json_mode: bool) -> None:
    """List G-code files on the printer."""
    try:
        from kiln.printers.base import file_list_note

        adapter = _get_adapter_from_ctx(ctx)
        file_list = adapter.list_files()
        click.echo(
            format_files(
                [f.to_dict() for f in file_list], json_mode=json_mode, not_listed=file_list_note(adapter)
            )
        )
    except click.ClickException:
        raise
    except PrinterError as exc:
        click.echo(
            format_error(
                f"Failed to list printer files: {_plain_words.said(exc)}. Verify the printer is online.",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to list printer files: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


# ---------------------------------------------------------------------------
# upload
# ---------------------------------------------------------------------------


@cli.command()
@click.argument("file_path", type=click.Path(exists=True))
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def upload(ctx: click.Context, file_path: str, json_mode: bool) -> None:
    """Upload a G-code file to the printer."""
    try:
        adapter = _get_adapter_from_ctx(ctx)
        result = adapter.upload_file(file_path)
        click.echo(format_action("upload", result.to_dict(), json_mode=json_mode))
    except click.ClickException:
        raise
    except PrinterError as exc:
        click.echo(
            format_error(
                f"Failed to upload file '{file_path}': {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to upload file '{file_path}': {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


# ---------------------------------------------------------------------------
# preflight
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--file", "-f", "file_path", default=None, type=click.Path(), help="Local G-code file to validate.")
@click.option(
    "--material",
    "-m",
    default=None,
    type=click.Choice(["PLA", "PETG", "ABS", "TPU", "ASA", "Nylon", "PC"]),
    help="Expected material — validates temps match.",
)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def preflight(ctx: click.Context, file_path: str | None, material: str | None, json_mode: bool) -> None:
    """Run pre-print safety checks.

    Validates printer state, temperatures, and connectivity.
    Optionally validates a local G-code file with --file.
    Use --material to verify temperatures match the filament type.
    """
    # The filament-change temperatures the live-printer filament doors read,
    # so the two never disagree.
    from kiln.gcode import filament_change_material
    from kiln.printers.base import PrinterStatus, unread_note

    try:
        adapter = _get_adapter_from_ctx(ctx)
        state = adapter.get_state()

        checks: list = []
        errors: list = []

        # Connected
        checks.append(
            {
                "name": "printer_connected",
                "passed": state.connected,
                "message": "Printer is connected" if state.connected else "Printer is offline",
            }
        )
        if not state.connected:
            errors.append("Printer is not connected / offline")

        # Idle
        is_idle = state.state == PrinterStatus.IDLE
        unread = unread_note(state)
        checks.append(
            {
                "name": "printer_idle",
                "passed": is_idle,
                "message": f"Printer state: {state.state.value}",
            }
        )
        if not is_idle:
            errors.append(unread or f"Printer is not idle (state: {state.state.value})")

        # No error
        no_error = state.state != PrinterStatus.ERROR
        checks.append(
            {
                "name": "no_errors",
                "passed": no_error,
                "message": "No errors" if no_error else "Printer is in error state",
            }
        )
        if not no_error:
            errors.append("Printer is in an error state")

        # Temperature safety
        MAX_TOOL, MAX_BED = 260.0, 110.0
        temp_warnings: list = []
        if state.tool_temp_actual is not None and state.tool_temp_actual > MAX_TOOL:
            temp_warnings.append(f"Tool temp ({state.tool_temp_actual:.1f}C) exceeds {MAX_TOOL:.0f}C")
        if state.bed_temp_actual is not None and state.bed_temp_actual > MAX_BED:
            temp_warnings.append(f"Bed temp ({state.bed_temp_actual:.1f}C) exceeds {MAX_BED:.0f}C")
        temps_safe = len(temp_warnings) == 0
        checks.append(
            {
                "name": "temperatures_safe",
                "passed": temps_safe,
                "message": "Temperatures within limits" if temps_safe else "; ".join(temp_warnings),
            }
        )
        if not temps_safe:
            errors.extend(temp_warnings)

        # Material check (optional).  Unchecked reads ``passed: None``: it
        # is not a pass, and it does not make the printer "not ready".
        if material:
            from kiln._pro_material_properties_bridge import (
                listed_temperatures,
                material_temperatures,
                temperatures_missing_sentence,
            )

            listed = filament_change_material(material)
            temps = (
                listed_temperatures(listed, "filament_change_nozzle", "filament_change_bed")
                if listed
                else material_temperatures(material)
            )
            mat_range = None
            if listed and not temps.missing:
                mat_range = (*temps.filament_change_nozzle, *temps.filament_change_bed)
            if temps.missing:
                checks.append(
                    {
                        "name": "material_match",
                        "passed": None,
                        "message": temperatures_missing_sentence(
                            temps,
                            name=material,
                            on_the_line=f"Kiln checks the printer's set temperatures against {material}'s range",
                            wont="did not check them",
                            then="run the check again",
                        ),
                    }
                )
            elif mat_range is None:
                checks.append(
                    {
                        "name": "material_match",
                        "passed": None,
                        "message": f"No temperature range on record for {material}, so its temperatures were not checked",
                    }
                )
            if mat_range:
                tool_min, tool_max, bed_min, bed_max = mat_range
                mat_warnings: list = []

                if (
                    state.tool_temp_target is not None
                    and state.tool_temp_target > 0
                    and not (tool_min <= state.tool_temp_target <= tool_max)
                ):
                    mat_warnings.append(
                        f"Tool target ({state.tool_temp_target:.0f}C) outside {material} range ({tool_min:g}-{tool_max:g}C)"
                    )

                if (
                    state.bed_temp_target is not None
                    and state.bed_temp_target > 0
                    and not (bed_min <= state.bed_temp_target <= bed_max)
                ):
                    mat_warnings.append(
                        f"Bed target ({state.bed_temp_target:.0f}C) outside {material} range ({bed_min:g}-{bed_max:g}C)"
                    )

                mat_ok = len(mat_warnings) == 0
                checks.append(
                    {
                        "name": "material_match",
                        "passed": mat_ok,
                        "message": f"{material} temps OK" if mat_ok else "; ".join(mat_warnings),
                    }
                )
                if not mat_ok:
                    errors.extend(mat_warnings)

        # File validation (optional)
        if file_path is not None:
            import os

            file_errors: list = []
            if not os.path.isfile(file_path):
                file_errors.append(f"File not found: {file_path}")
            elif not file_path.lower().endswith((".gcode", ".gco", ".g")):
                file_errors.append(f"Unsupported extension: {os.path.splitext(file_path)[1]}")
            file_ok = len(file_errors) == 0
            checks.append(
                {
                    "name": "file_valid",
                    "passed": file_ok,
                    "message": "File OK" if file_ok else "; ".join(file_errors),
                }
            )
            if not file_ok:
                errors.extend(file_errors)

        ready = all(c["passed"] is not False for c in checks)

        if json_mode:
            import json

            click.echo(
                json.dumps(
                    {
                        "status": "success",
                        "data": {
                            "ready": ready,
                            "checks": checks,
                            "errors": errors,
                        },
                    },
                    indent=2,
                )
            )
        else:
            for c in checks:
                symbol = "NOT CHECKED" if c["passed"] is None else "PASS" if c["passed"] else "FAIL"
                click.echo(f"  [{symbol}] {c['name']}: {c['message']}")
            click.echo()
            if ready:
                click.echo("Ready to print.")
            else:
                click.echo(f"Not ready: {'; '.join(errors)}")

        if not ready:
            sys.exit(1)

    except click.ClickException:
        raise
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


# ---------------------------------------------------------------------------
# print
# ---------------------------------------------------------------------------


@cli.command("print")
@click.argument("files", nargs=-1)
@click.option("--status", "show_status", is_flag=True, help="Show print status instead of starting a print.")
@click.option("--queue", "use_queue", is_flag=True, help="Submit files to the job queue for sequential printing.")
@click.option("--skip-preflight", is_flag=True, help="Skip automatic pre-print safety checks.")
@click.option("--dry-run", is_flag=True, help="Preview what would happen without actually printing.")
@click.option("--plate", "plate_number", type=click.IntRange(min=1), default=1, help="Plate number for multi-plate 3MF files (Bambu). Default 1.")
@click.option("--use-ams/--no-ams", default=None, help="Enable AMS filament feeding (Bambu). Default: auto-detect. Use --no-ams to force external spool.")
@click.option(
    "--ams-mapping",
    type=str,
    default=None,
    help="The AMS tray per extruder by the printer's tray id, comma-separated (e.g. '0,1'; unit B starts at 4, an AMS HT is 128+). Implies --use-ams.",
)
@click.option("--no-nozzle-check", is_flag=True, help="Disable nozzle clumping/blob detection (Bambu). Use when prints trigger false HMS 0300-8014 errors.")
@click.option("--timelapse/--no-timelapse", default=None, help="Whether the printer records its own timelapse of this print (Bambu). Default: follow your answer about print videos.")
@click.option(
    "--preview-token", "preview_tokens", multiple=True,
    help="Preview sign-off token from issue_preview_token, one per file in order. Required: a print is shown before it starts.",
)
@click.option("--object", "object_name", type=str, default=None, help="Extract and print a single object from a multi-object .gcode.3mf (Bambu). Partial name match supported (e.g. 'cap').")
@click.option("--list-objects", is_flag=True, help="List named objects on the plate of a .gcode.3mf file, then exit.")
@click.option(
    "--dont-keep", is_flag=True,
    help="Keep no record of this print once it ends: while it prints, Kiln keeps only what it needs to stay safe.",
)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def print_cmd(
    ctx: click.Context,
    files: tuple,
    show_status: bool,
    use_queue: bool,
    skip_preflight: bool,
    dry_run: bool,
    plate_number: int,
    use_ams: bool | None,
    ams_mapping: str | None,
    no_nozzle_check: bool,
    timelapse: bool | None,
    preview_tokens: tuple[str, ...],
    object_name: str | None,
    list_objects: bool,
    dont_keep: bool,
    json_mode: bool,
) -> None:
    """Start a print or check print status.

    Pass a file name/path to start printing.  Use --status to check progress.
    Pass multiple files (or a glob like *.gcode) to batch print.

    If the argument is a local file that exists on disk, it will be
    auto-uploaded to the printer first, then printing starts immediately.
    If it's a file name already on the printer, it starts directly.

    With --queue, multiple files are submitted to the job scheduler and
    printed sequentially as each one finishes.

    Use --object to extract and print a single object from a multi-object
    Bambu .gcode.3mf file (e.g. --object "cap" to print just the lid).
    """
    if dont_keep:
        if use_queue:
            click.echo(
                format_error(
                    "--dont-keep is for a print started now; the queue keeps its own list of jobs. "
                    "Nothing was queued.",
                    code="DONT_KEEP_NOT_QUEUED",
                    json_mode=json_mode,
                )
            )
            sys.exit(1)
        from kiln.print_keeping import mark_call_not_kept

        mark_call_not_kept()
    if timelapse and use_queue:
        # The queue starts each job later with its own settings: dropped
        # quietly, the person would find no video after the print.
        click.echo(
            format_error(
                "--timelapse is for a print started now; the queue does not carry it. Nothing was queued.",
                code="TIMELAPSE_NOT_QUEUED",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    import glob as _glob
    import os

    # --list-objects: inspect plate objects without needing a printer connection
    if list_objects:
        if not files or len(files) != 1:
            click.echo(
                format_error(
                    "--list-objects requires exactly one .gcode.3mf file.",
                    code="INVALID_ARGS",
                    json_mode=json_mode,
                )
            )
            sys.exit(1)
        source_file = files[0]
        if not os.path.isfile(source_file):
            click.echo(format_error(f"File not found: {source_file}", code="FILE_NOT_FOUND", json_mode=json_mode))
            sys.exit(1)

        from kiln.generation.validation import list_plate_objects as _list_plate_objects

        try:
            plate_info = _list_plate_objects(source_file, plate_number=plate_number)
        except (ValueError, FileNotFoundError) as exc:
            click.echo(format_error(str(exc), code="LIST_OBJECTS_FAILED", json_mode=json_mode))
            sys.exit(1)

        if json_mode:
            import json as _json

            click.echo(_json.dumps(plate_info, indent=2))
        else:
            objects = plate_info.get("objects", [])
            click.echo(f"Plate {plate_number} — {len(objects)} object(s):")
            for obj in objects:
                area = obj.get("area_mm2", 0)
                click.echo(f"  {obj['name']}  (label_id={obj['label_id']}, {area:.0f} mm²)")
            bed = plate_info.get("bed_type", "unknown")
            colors = plate_info.get("filament_colors", [])
            click.echo(f"  Bed: {bed}  Filaments: {', '.join(colors) if colors else 'N/A'}")
        return

    try:
        # A print's status is asked of the printer; anything else asks to print.
        asked_to_print = bool(files) and not show_status
        adapter = _adapter_to_print(ctx, json_mode=json_mode) if asked_to_print else _get_adapter_from_ctx(ctx)

        # --object: extract a single object from a multi-object .gcode.3mf
        if object_name is not None:
            if show_status:
                click.echo(format_error("--object cannot be used with --status.", code="INVALID_ARGS", json_mode=json_mode))
                sys.exit(1)
            if use_queue:
                click.echo(format_error("--object cannot be used with --queue.", code="INVALID_ARGS", json_mode=json_mode))
                sys.exit(1)
            if not files or len(files) != 1:
                click.echo(
                    format_error(
                        "--object requires exactly one .gcode.3mf file.",
                        code="INVALID_ARGS",
                        json_mode=json_mode,
                    )
                )
                sys.exit(1)
            source_file = files[0]
            if not os.path.isfile(source_file):
                click.echo(
                    format_error(
                        f"File not found: {source_file}",
                        code="FILE_NOT_FOUND",
                        json_mode=json_mode,
                    )
                )
                sys.exit(1)

            from kiln.generation.validation import extract_plate_object_gcode

            if not json_mode:
                click.echo(f"Extracting object {object_name!r} from {os.path.basename(source_file)}...")
            try:
                extract_result = extract_plate_object_gcode(
                    source_file,
                    object_name,
                    plate_number=plate_number,
                )
            except ValueError as exc:
                click.echo(format_error(str(exc), code="EXTRACT_FAILED", json_mode=json_mode))
                sys.exit(1)

            extracted_path = extract_result["output_path"]
            if not json_mode:
                click.echo(
                    f"Extracted {extract_result['matched_object']['name']} → "
                    f"{os.path.basename(extracted_path)} "
                    f"({extract_result['kept_lines']} lines)"
                )

            # Replace files tuple with the extracted gcode so the normal
            # upload+print flow handles it.
            files = (extracted_path,)

        if show_status or not files:
            state = adapter.get_state()
            job = adapter.get_job()
            click.echo(format_status(state.to_dict(), _job_with_learned_time(job, adapter, state), json_mode=json_mode))
            return

        # Expand globs in file list
        expanded: list = []
        for f in files:
            if "*" in f or "?" in f:
                matched = sorted(_glob.glob(f))
                expanded.extend(matched)
            else:
                expanded.append(f)

        if not expanded:
            click.echo(format_error("No files matched.", code="NO_FILES", json_mode=json_mode))
            sys.exit(1)

        # Hard gate direct print starts while emergency latch is active.
        if not use_queue:
            safety_printer = _resolve_emergency_printer_name(ctx)
            estop_status = _emergency_latch_status(safety_printer)
            if estop_status and bool(estop_status.get("latched")):
                click.echo(
                    format_error(
                        _emergency_block_message(safety_printer, estop_status),
                        code="E_STOP_LATCHED",
                        json_mode=json_mode,
                    )
                )
                sys.exit(1)

        # Batch mode: queue multiple files
        if len(expanded) > 1 and use_queue:
            import json as _json
            import uuid

            from kiln.persistence import get_db

            db = get_db()
            import time as _time

            queued = []
            for f in expanded:
                file_name = f
                if os.path.isfile(f):
                    if not json_mode:
                        click.echo(f"Uploading {f}...")
                    upload_result = adapter.upload_file(f)
                    if not upload_result.success:
                        click.echo(
                            format_error(
                                f"Failed to upload {f}: {upload_result.message}",
                                code="UPLOAD_FAILED",
                                json_mode=json_mode,
                            )
                        )
                        continue
                    file_name = upload_result.file_name or os.path.basename(f)

                cli_gate(
                    "kiln print --queue", f,
                    preview_tokens[expanded.index(f)] if expanded.index(f) < len(preview_tokens) else None,
                    printer_name=ctx.obj.get("printer"), json_mode=json_mode,
                )
                job_id = str(uuid.uuid4())[:8]
                db.save_job(
                    {
                        "id": job_id,
                        "file_name": file_name,
                        "printer_name": None,
                        "status": "queued",
                        "priority": 0,
                        "submitted_by": "cli",
                        "submitted_at": _time.time(),
                        "started_at": None,
                        "completed_at": None,
                        "error_message": None,
                    }
                )
                queued.append({"job_id": job_id, "file_name": file_name})

            if json_mode:
                click.echo(
                    _json.dumps(
                        {
                            "status": "success",
                            "data": {"queued": queued, "count": len(queued)},
                        },
                        indent=2,
                    )
                )
            else:
                click.echo(f"Queued {len(queued)} file(s) for sequential printing.")
                for q in queued:
                    click.echo(f"  {q['job_id']}: {q['file_name']}")
            return

        # Single file (or first of batch without --queue)
        if len(expanded) > 1 and not use_queue and not json_mode:
            click.echo(f"Printing {len(expanded)} files sequentially (use --queue for background)...")

        # Auto-preflight: check printer is ready before starting
        _preflight_state = None
        if not skip_preflight:
            try:
                state = adapter.get_state()
                _preflight_state = state
                preflight_errors = []
                preflight_warnings = []
                if state.state.value in ("error", "offline"):
                    preflight_errors.append(f"Printer is {state.state.value}")
                if state.tool_temp_actual is not None and state.tool_temp_actual > 50 and state.state.value == "idle":
                    preflight_warnings.append(f"Hotend is already warm ({state.tool_temp_actual:.0f}°C) while idle")
                if preflight_errors:
                    msg = "Pre-flight check failed: " + "; ".join(preflight_errors)
                    click.echo(format_error(msg, code="PREFLIGHT_FAILED", json_mode=json_mode))
                    if not json_mode:
                        click.echo("Use --skip-preflight to bypass.")
                    sys.exit(1)
                if not json_mode:
                    for warning in preflight_warnings:
                        click.echo(f"Pre-flight advisory: {warning}")
                    click.echo("Pre-flight ✓")
            except Exception as exc:
                logger.debug("Preflight check itself failed: %s", exc)  # Don't block printing if preflight itself fails

        # Dry-run: show what would happen without actually printing
        if dry_run:
            import json as _json

            summary = {
                "dry_run": True,
                "files": [os.path.basename(f) for f in expanded],
                "local_upload_needed": [f for f in expanded if os.path.isfile(f)],
                "preflight": "passed" if not skip_preflight else "skipped",
                "printer_status": _preflight_state.state.value if _preflight_state else "unknown",
                "action": "Would start printing" if len(expanded) == 1 else f"Would print {len(expanded)} files",
            }
            if json_mode:
                click.echo(_json.dumps(summary, indent=2))
            else:
                click.echo("Dry run — no actions taken:")
                click.echo(f"  Files: {', '.join(summary['files'])}")
                uploads = summary["local_upload_needed"]
                if uploads:
                    click.echo(f"  Would upload: {', '.join(os.path.basename(u) for u in uploads)}")
                click.echo(f"  Preflight: {summary['preflight']}")
                click.echo(f"  Action: {summary['action']}")
            return

        from kiln.printers.bambu import BambuAdapter as _BambuAdapter

        if not isinstance(adapter, _BambuAdapter) and (
            use_ams is not None or ams_mapping is not None
        ):
            # These flags are Bambu AMS instructions.  Dropped quietly, `kiln
            # print --ams-mapping 0,1` at a Klipper MMU would "succeed" and
            # print from whatever the MMU's own tool map said.  A flag Kiln
            # cannot honor is an error, said before anything is uploaded,
            # and the message names what the printer does have.
            click.echo(
                format_error(
                    _ams_flags_unsupported_message(adapter),
                    code="AMS_UNSUPPORTED_ON_PRINTER",
                    json_mode=json_mode,
                )
            )
            sys.exit(1)
        if timelapse and not isinstance(adapter, _BambuAdapter):
            # Same rule: a start on this printer has no timelapse switch.
            click.echo(
                format_error(
                    "Kiln can turn on the printer's own timelapse only on a Bambu printer. Nothing was started. "
                    "Leave off --timelapse to print, or turn timelapse on at the printer or in its own app.",
                    code="TIMELAPSE_UNSUPPORTED_ON_PRINTER",
                    json_mode=json_mode,
                )
            )
            sys.exit(1)

        for i, f in enumerate(expanded):
            file_name = f
            if os.path.isfile(f):
                _cli_slots_refusal(
                    adapter, json_mode, f, use_ams=use_ams, ams_mapping=ams_mapping, plate_number=plate_number,
                )
            # Shown before it starts.  One token per file, in order; the
            # clearance it grants covers this file's start below.
            window = cli_gate(
                "kiln print", f, preview_tokens[i] if i < len(preview_tokens) else None,
                printer_name=ctx.obj.get("printer"), json_mode=json_mode,
                spools={
                    "use_ams": True if ams_mapping is not None else use_ams,
                    "ams_mapping": f"[{ams_mapping.strip().strip(',')}]" if ams_mapping else None,
                    "plate_number": plate_number,
                },
            )
            if os.path.isfile(f):
                if not json_mode:
                    click.echo(f"Uploading {f}...")
                upload_result = adapter.upload_file(f)
                if not upload_result.success:
                    click.echo(
                        format_error(
                            upload_result.message
                            or f"Upload failed for '{f}' — check printer storage and connectivity",
                            code="UPLOAD_FAILED",
                            json_mode=json_mode,
                        )
                    )
                    sys.exit(1)
                file_name = upload_result.file_name or os.path.basename(f)

            # Build kwargs for Bambu-specific print parameters.
            # Only pass these to adapters that accept **kwargs (Bambu,
            # OctoPrint, Moonraker).  Avoids TypeError on adapters
            # with a strict start_print(file_name) signature.
            print_kwargs: dict[str, Any] = {"keep_record": False} if dont_keep else {}
            from kiln.printers.bambu import BambuAdapter

            is_bambu = isinstance(adapter, BambuAdapter)
            if is_bambu:
                if plate_number != 1:
                    print_kwargs["plate_number"] = plate_number
                # Parse --ams-mapping (e.g. "0,1") into list[int].
                if ams_mapping is not None:
                    try:
                        parsed_ams_mapping = [int(x.strip()) for x in ams_mapping.split(",") if x.strip()]
                    except ValueError:
                        click.echo(
                            format_error(
                                f"Invalid --ams-mapping value: {ams_mapping!r}. "
                                "Expected comma-separated integers (e.g. '0,1').",
                                code="INVALID_AMS_MAPPING",
                                json_mode=json_mode,
                            )
                        )
                        sys.exit(1)
                    print_kwargs["ams_mapping"] = parsed_ams_mapping
                    print_kwargs["use_ams"] = True
                elif use_ams is not None:
                    print_kwargs["use_ams"] = use_ams
                from kiln.printers.print_gate import answer_one_color

                answer_one_color(use_ams)
                if no_nozzle_check:
                    print_kwargs["nozzle_clog_detect"] = False
                if timelapse is not None:
                    print_kwargs["timelapse"] = timelapse
                # Pass local file path so the adapter can inspect 3MF
                # metadata for auto-detection of filament count.
                if os.path.isfile(f):
                    print_kwargs["local_file_path"] = os.path.abspath(f)

            # A plate that still holds the last print is never started onto:
            # the file's own start sequence crosses the plate.  A file
            # planned beside it the quiet way is judged at the gate.
            _cli_start_refusal(adapter, json_mode, file_name=file_name, local_path=print_kwargs.get("local_file_path"))
            # A print of a saved goal's part tells the goal its filament; the
            # start's own record carries it either way, so this waits a
            # moment for the answer and says it, or says nothing.
            from kiln._pro_goal_material_bridge import door as _goal_door
            from kiln.printer_added import terminal_asks

            with _goal_door(via="cli") as goal_ask, terminal_asks():
                result = adapter.start_print(file_name, **print_kwargs)
            started = _with_window(result.to_dict(), window)
            monitor = _unwatched_start(ctx, result)
            click.echo(format_action("start", {**started, "monitor": monitor} if monitor else started, json_mode=json_mode))
            if not json_mode and (spool := getattr(result, "spool_said", None)):
                click.echo(spool)
            if monitor and not json_mode:
                _say_unwatched(monitor)
            if getattr(result, "success", False):
                from kiln.cli.printer_added_terminal import say_before_print

                say_before_print(adapter, ask=not json_mode)
            goal_said = goal_ask.wait(3.0)
            if not json_mode and goal_said and goal_said.get("recorded") and goal_said.get("brief_id"):
                click.echo(f"Goal {goal_said['brief_id']} now knows this printed in {goal_said.get('material', '')}.")

            # For batch without queue: only start the first file
            if len(expanded) > 1 and i == 0:
                remaining = [os.path.basename(x) for x in expanded[1:]]
                if not json_mode:
                    click.echo(f"\nRemaining files ({len(remaining)}) need --queue to print automatically:")
                    for r in remaining:
                        click.echo(f"  - {r}")
                break

    except click.ClickException:
        raise
    except Exception as exc:
        click.echo(
            format_error(
                f"Print operation failed: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


# ---------------------------------------------------------------------------
# cancel / pause / resume
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def cancel(ctx: click.Context, json_mode: bool) -> None:
    """Cancel the current print job.

    Ends with 0 once the printer shows the print stopped, 1 when the printer
    turned the cancel down, and 2 when it took the cancel and has not shown it.
    """
    try:
        adapter = _get_adapter_from_ctx(ctx)
        # This process sends the stop and exits; the ending is seen by
        # whatever is watching the printer, usually the running server. The
        # intent has to be durable to survive that gap, and note_cancel_
        # requested is what makes it so -- so this reads like the others.
        from kiln.printers import shown

        result = shown.cancel_print(adapter)
        click.echo(format_action("cancel", result.to_dict(), json_mode=json_mode))
        if not result.success:
            sys.exit(2 if shown.not_shown(result) else 1)
    except click.ClickException:
        raise
    except PrinterError as exc:
        click.echo(
            format_error(
                f"Failed to cancel print: {_plain_words.said(exc)}. Is a print currently running?",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to cancel print: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


@cli.command()
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.option(
    "--option",
    "-o",
    "options",
    multiple=True,
    type=click.Choice(["bed_leveling", "vibration", "flow", "all"]),
    help="Calibration routine(s) to run. Repeat for multiple. Default: bed_leveling.",
)
@click.pass_context
def calibrate(ctx: click.Context, json_mode: bool, options: tuple[str, ...]) -> None:
    """Run printer calibration (bed leveling, Z offset, vibration).

    Ends with 0 when it worked, 1 when it did not, and 2 when the command
    went out but Kiln could not confirm what the printer did.
    """
    try:
        adapter = _get_adapter_from_ctx(ctx)
        from kiln.gcode import calibration_refusal

        if (refused := calibration_refusal(adapter)) is not None:
            click.echo(format_error(refused, code="PRINTER_BUSY", json_mode=json_mode))
            sys.exit(1)
        opt_list: list[str] | None = list(options) if options else None
        result = adapter.run_calibration(options=opt_list)
        click.echo(format_action("calibrate", result.to_dict(), json_mode=json_mode))
        from kiln.level_bed import exit_code

        if code := exit_code(result.to_dict()):
            sys.exit(code)
    except click.ClickException:
        raise
    except PrinterError as exc:
        click.echo(
            format_error(
                f"Failed to run calibration: {_plain_words.said(exc)}. Is the printer idle?",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to run calibration: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


@cli.command()
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def pause(ctx: click.Context, json_mode: bool) -> None:
    """Pause the current print job.

    Ends with 0 once the printer shows the print paused, 1 when the printer
    turned the pause down, and 2 when it took the pause and has not shown it.
    """
    try:
        adapter = _get_adapter_from_ctx(ctx)
        from kiln.printers import shown

        result = shown.pause_print(adapter)
        click.echo(format_action("pause", result.to_dict(), json_mode=json_mode))
        if not result.success:
            sys.exit(2 if shown.not_shown(result) else 1)
    except click.ClickException:
        raise
    except PrinterError as exc:
        click.echo(
            format_error(
                f"Failed to pause print: {_plain_words.said(exc)}. Is a print currently running?",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to pause print: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


def _hardware_lines(note: dict) -> list[str]:
    """A hardware-stop note (kiln.hardware_stops) as lines for the terminal."""
    lines = [f"  Hardware: {note['say']}"]
    lines += [f"    {n}. {step}" for n, step in enumerate(note.get("steps") or (), 1)]
    if note.get("stage") == "now":
        lines.append("    When every piece is in and sits level with or below the top of the print: "
                     "kiln resume --hardware-in")
    return lines


@cli.command()
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.option(
    "--force",
    is_flag=True,
    help=(
        "Send the resume even if Kiln thinks the printer isn't paused. "
        "Use when the printer's screen disagrees with what Kiln reports."
    ),
)
@click.option(
    "--hardware-in",
    "hardware_confirmed",
    is_flag=True,
    help=(
        "At a hardware stop: every nut, magnet or bearing for this stop is in "
        "and sits level with or below the top of the print."
    ),
)
@click.pass_context
def resume(ctx: click.Context, json_mode: bool, force: bool, hardware_confirmed: bool) -> None:
    """Resume a paused print job."""
    try:
        safety_printer = _resolve_emergency_printer_name(ctx)
        estop_status = _emergency_latch_status(safety_printer)
        if estop_status and bool(estop_status.get("latched")):
            click.echo(
                format_error(
                    _emergency_block_message(safety_printer, estop_status),
                    code="E_STOP_LATCHED",
                    json_mode=json_mode,
                )
            )
            sys.exit(1)
        adapter = _get_adapter_from_ctx(ctx)
        confirmed = {"hardware_confirmed": True} if hardware_confirmed else {}
        result = adapter.resume_print(force=force, **confirmed)
        click.echo(format_action("resume", result.to_dict(), json_mode=json_mode))
        if getattr(result, "code", None) == "HARDWARE_NOT_CONFIRMED":
            # Waiting for a person's hands: the steps, and the way through.
            if not json_mode and result.hardware:
                click.echo("\n".join(_hardware_lines(result.hardware)[1:]))
            sys.exit(3)
    except click.ClickException:
        raise
    except PrinterError as exc:
        click.echo(
            format_error(
                f"Failed to resume print: {_plain_words.said(exc)}. Is the print currently paused?",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to resume print: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


# ---------------------------------------------------------------------------
# emergency-stop / emergency-status / emergency-clear
# ---------------------------------------------------------------------------


#: How long a stop typed at a terminal runs before the person is told to go
#: to the machine.  The stop goes on being sent, and its answer still comes.
_STOP_HEADS_UP_S = 5.0


@contextlib.contextmanager
def _heads_up_when_slow(printer: str | None = None) -> Iterator[None]:
    """While a stop is out, say once on stderr that the printer has not
    answered it, when it has not within :data:`_STOP_HEADS_UP_S`."""
    who = printer if printer and printer != "default" else "the printer"

    def _say() -> None:
        with contextlib.suppress(Exception):
            click.echo(
                f"No answer from {who} yet. If it is still moving or heating, switch it off at its power switch "
                "now. Kiln is still trying to stop it.",
                err=True,
            )

    waiting = threading.Timer(_STOP_HEADS_UP_S, _say)
    waiting.daemon = True
    waiting.start()
    try:
        yield
    finally:
        waiting.cancel()


def _refuse_a_stop(why: str, code: str, json_mode: bool) -> NoReturn:
    """Say why no stop went out, that none did, and what to do at the machine; exit 1."""
    from kiln.emergency import no_stop_sent

    click.echo(format_error(no_stop_sent(why), code=code, json_mode=json_mode))
    sys.exit(1)


def _say_a_stop_failed(exc: Exception, sending: bool, json_mode: bool) -> NoReturn:
    """A stop that ended in *exc*, in words, with what to do at the machine;
    exit 1.  *sending* is whether it had begun to go out."""
    why = f"Kiln couldn't carry out the emergency stop: {_plain_words.said(exc)}"
    if not sending:
        _refuse_a_stop(why, "EMERGENCY_STOP_FAILED", json_mode)
    message = f"{why.rstrip('.')}. If a printer is still moving or heating, switch it off at its power switch."
    click.echo(format_error(message, code="EMERGENCY_STOP_FAILED", json_mode=json_mode))
    sys.exit(1)


def _saved_for_a_stop(printer_name: str | None) -> str | None:
    """The saved printer a stop's *printer_name* is about, the way
    :func:`_reach_saved_printers` takes it: ``None``, the active one, when it
    names none or is ``default``, the name the tools give the active one."""
    from kiln.registry import ACTIVE_ALIAS

    named = (printer_name or "").strip()
    return None if named.lower() == ACTIVE_ALIAS and named not in _list_configured_printer_names() else named or None


def _refuse_a_blank_name(printer_name: str | None, json_mode: bool) -> None:
    """A stop given an empty printer name is refused: it names nobody, and
    stopping the active printer instead would leave the one meant running."""
    if printer_name is not None and not printer_name.strip():
        _refuse_a_stop(
            "The printer name given is empty, so Kiln can't tell which printer to stop.", "INVALID_ARGS", json_mode,
        )


def _say_the_stop(
    data: dict[str, Any], missed: list[str], json_mode: bool, *, held: set[str] | None = None,
    left_out: dict[str, str] | None = None,
) -> None:
    """Say how an emergency stop went: success only when every printer it
    was aimed at confirmed it, the records either way.  A stop that did not
    reach a printer exits 1 and tells the person to stop it at the machine.
    Only a printer in *held* (its stop latched) is said to be held; a stop
    Kiln declined sent nothing, holds nothing, and is said in its record's
    own words.  One that never went out is said with why: from *left_out*
    (:func:`_reach_saved_printers`), else its record's own words."""
    if not missed:
        click.echo(format_response("success", data=data, json_mode=json_mode))
        return
    from kiln.emergency import NO_STOP_SENT, TOOK_THE_STOP, no_stop_sent
    from kiln.registry import printer_names

    def _name(printer: str) -> str:
        return next((n for n in printer_names(printer) if n != "default"), "the printer")

    records = data.get("results") or ([data["emergency_stop"]] if data.get("emergency_stop") else [])

    def _never_sent(printer: str) -> str | None:
        """What to say of a stop that did not go out at all, else ``None``."""
        said = next((str(r.get("error") or "") for r in records if r.get("printer_id") == printer), None)
        if said is not None and NO_STOP_SENT not in said:
            return None
        why = (left_out or {}).get(printer) or said
        return no_stop_sent(why) if why else None

    held_names = [m for m in missed if (held is None or m in held) and _never_sent(m) is None]
    sentences: list[str] = []

    def _took_it(printer: str) -> str | None:
        """The record's own words for a stop the printer took and did not show, else ``None``."""
        said = next((str(r.get("error") or "") for r in records if r.get("printer_id") == printer), "")
        return said if TOOK_THE_STOP in said else None

    unreached = [m for m in held_names if _took_it(m) is None]
    if unreached:
        names = ", ".join(_name(m) for m in unreached)
        sentences.append(
            f"Kiln could not confirm the emergency stop reached {names}. Kiln will start nothing on "
            f"{'it' if len(unreached) == 1 else 'them'} until the stop is cleared."
        )
    for took in (m for m in held_names if _took_it(m) is not None):
        sentences.append(f"{_name(took)}: {_took_it(took)} Kiln will start nothing on it until the stop is cleared.")
    for missed_name in missed:
        if missed_name in held_names:
            continue
        if never := _never_sent(missed_name):
            sentences.append(never)
            continue
        said = next(
            (str(r.get("error") or "") for r in records if r.get("printer_id") == missed_name and r.get("error")),
            "",
        )
        sentences.append(said or f"Kiln did not stop {_name(missed_name)}.")
    if not any(NO_STOP_SENT in sentence for sentence in sentences):
        sentences.append("If a printer is still moving or heating, switch it off at its power switch.")
    error = {"code": "EMERGENCY_STOP_NOT_CONFIRMED", "message": " ".join(sentences)}
    click.echo(format_response("error", data=data, error=error, json_mode=json_mode))
    sys.exit(1)


@cli.command("emergency-stop")
@click.option("--printer", "printer_name", default=None, help="Target printer name (default: active printer).")
@click.option("--all", "all_printers", is_flag=True, help="Stop all known printers.")
@click.option(
    "--reason",
    default="user_request",
    help="Reason code (e.g. user_request, thermal_runaway, software_fault).",
)
@click.option("--source", default="cli", help="Source label for audit context.")
@click.option("--note", default=None, help="Optional operator note.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def emergency_stop_cmd(
    ctx: click.Context,
    printer_name: str | None,
    all_printers: bool,
    reason: str,
    source: str,
    note: str | None,
    json_mode: bool,
) -> None:
    """Trigger emergency stop for one printer or all printers."""
    if all_printers and printer_name:
        _refuse_a_stop("Use either --printer or --all, not both.", "INVALID_ARGS", json_mode)
    if not all_printers:
        _refuse_a_blank_name((ctx.obj or {}).get("printer") if printer_name is None else printer_name, json_mode)

    sending = False
    try:
        from kiln.emergency import NO_PRINTER_STOPPED, EmergencyReason, get_emergency_coordinator, no_stop_sent

        try:
            reason_enum = EmergencyReason(str(reason or "user_request").strip().lower())
        except ValueError:
            valid = ", ".join(r.value for r in EmergencyReason)
            _refuse_a_stop(f"Invalid reason {reason!r}. Valid reasons: {valid}.", "INVALID_ARGS", json_mode)

        coord = get_emergency_coordinator()
        if all_printers:
            from kiln.cli.config import configured_printer_name

            saved: dict[str, str | None] = {name: name for name in _list_configured_printer_names()}
            if configured_printer_name(None):
                saved["default"] = None
            with _heads_up_when_slow():
                left_out = _reach_saved_printers(saved)
                sending = True
                records = coord.emergency_stop_all(reason=reason_enum, source=source, note=note)
            payload: dict[str, Any] = {
                "count": len(records),
                "results": [r.to_dict() for r in records],
            }
            # A saved printer that could not be opened got no stop, so a stop
            # of every printer did not stop it.
            answered = {r.printer_id for r in records}
            never_sent = [n for n in left_out if n not in answered and (n != "default" or len(left_out) == 1)]
            if never_sent:
                payload["not_reached"] = [
                    {"printer_name": n, "error": no_stop_sent(left_out[n])} for n in never_sent
                ]
            if not records:
                click.echo(
                    format_response(
                        "error",
                        data=payload,
                        error={"code": "NO_PRINTER_REACHED", "message": NO_PRINTER_STOPPED},
                        json_mode=json_mode,
                    )
                )
                sys.exit(1)
            missed = [r.printer_id for r in records if not r.success] + never_sent
            _say_the_stop(
                payload, missed, json_mode, held={m for m in missed if coord.is_stopped(m)}, left_out=left_out,
            )
            return

        target = _resolve_emergency_printer_name(ctx, printer_name)
        with _heads_up_when_slow(target):
            left_out = _reach_saved_printers(
                {target: _saved_for_a_stop(printer_name or (ctx.obj or {}).get("printer"))}
            )
            sending = True
            record = coord.emergency_stop(target, reason=reason_enum, source=source, note=note)
        missed = [] if record.success else [record.printer_id]
        _say_the_stop(
            {"printer": target, "emergency_stop": record.to_dict()},
            missed,
            json_mode,
            held={m for m in missed if coord.is_stopped(m)},
            left_out=left_out,
        )
    except Exception as exc:
        _say_a_stop_failed(exc, sending, json_mode)


@cli.command("emergency-status")
@click.option("--printer", "printer_name", default=None, help="Target printer name (default: active printer).")
@click.option("--all", "all_printers", is_flag=True, help="Show status for all known printers.")
@click.option("--include-unlatched", is_flag=True, help="Include printers that are not currently latched.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def emergency_status_cmd(
    ctx: click.Context,
    printer_name: str | None,
    all_printers: bool,
    include_unlatched: bool,
    json_mode: bool,
) -> None:
    """Show emergency latch status for one printer or the fleet."""
    if all_printers and printer_name:
        click.echo(
            format_error(
                "Use either --printer or --all, not both.",
                code="INVALID_ARGS",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    try:
        from kiln.emergency import get_emergency_coordinator

        coord = get_emergency_coordinator()
        if all_printers:
            rows = coord.list_latch_statuses(include_unlatched=include_unlatched)
            click.echo(
                format_response(
                    "success",
                    data={"count": len(rows), "emergency_status": rows},
                    json_mode=json_mode,
                )
            )
            return

        target = _resolve_emergency_printer_name(ctx, printer_name)
        status = coord.get_latch_status(target)
        click.echo(format_response("success", data={"printer": target, "emergency_status": status}, json_mode=json_mode))
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to read emergency status: {_plain_words.said(exc)}",
                code="EMERGENCY_STATUS_FAILED",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


@cli.command("emergency-clear")
@click.option("--printer", "printer_name", default=None, help="Target printer name (default: active printer).")
@click.option("--ack-note", required=True, help="Acknowledgement note required to clear latch.")
@click.option("--ack-by", default=None, help="Operator identifier for audit.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def emergency_clear_cmd(
    ctx: click.Context,
    printer_name: str | None,
    ack_note: str,
    ack_by: str | None,
    json_mode: bool,
) -> None:
    """Acknowledge and clear an emergency latch."""
    target = _resolve_emergency_printer_name(ctx, printer_name)
    actor = (ack_by or "").strip() or os.environ.get("USER", "operator")
    try:
        from kiln.emergency import get_emergency_coordinator

        coord = get_emergency_coordinator()
        result = coord.clear_stop_with_ack(target, acknowledged_by=actor, ack_note=ack_note)
        if not result.get("success"):
            click.echo(
                format_error(
                    str(result.get("message") or "Failed to clear emergency latch."),
                    code="E_STOP_CLEAR_BLOCKED",
                    json_mode=json_mode,
                )
            )
            sys.exit(1)

        click.echo(
            format_response(
                "success",
                data={"printer": target, "cleared": True, "emergency_status": result.get("status")},
                json_mode=json_mode,
            )
        )
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to clear emergency latch: {_plain_words.said(exc)}",
                code="EMERGENCY_CLEAR_FAILED",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


# ---------------------------------------------------------------------------
# temp
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--tool", "tool_temp", type=float, default=None, help="Set hotend temperature (°C).")
@click.option("--bed", "bed_temp", type=float, default=None, help="Set bed temperature (°C).")
@click.option("--printer", "printer_name", default=None, help="Target printer name (default: active printer).")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def temp(
    ctx: click.Context,
    tool_temp: float | None,
    bed_temp: float | None,
    printer_name: str | None,
    json_mode: bool,
) -> None:
    """Get or set printer temperatures.

    With no flags, shows current temperatures.  Pass --tool and/or --bed to
    set target temperatures.
    """
    try:
        adapter = _get_adapter_from_ctx(ctx)

        if tool_temp is None and bed_temp is None:
            state = adapter.get_state()
            data = {
                "tool_actual": state.tool_temp_actual,
                "tool_target": state.tool_temp_target,
                "bed_actual": state.bed_temp_actual,
                "bed_target": state.bed_temp_target,
            }
            click.echo(format_response("success", data=data, json_mode=json_mode))
            return

        # The ceilings come from the machine's own safety profile — the same
        # resolver set_temperature uses over MCP — not from a pair of numbers
        # typed here.  A hardcoded pair is wrong in BOTH directions: it lets
        # a 250°C hotend be driven to 300, the unidentified-hotend hazard,
        # and it refuses a legitimate 350°C on the machines rated for it.  A
        # false "safe" is the error direction that damages hardware, so no
        # copy of the ceilings lives here.
        from kiln.printers.base import outcome_printer_name
        from kiln.server import (
            _emergency_latch_error,
            _get_temp_limits,
            _resolve_effective_printer_name,
        )

        max_tool, max_bed = _get_temp_limits(printer_name)

        # Heat stays off on an emergency-stopped machine, the rule
        # set_temperature keeps; turning a heater off is always allowed.
        # Asked under both names one machine answers to.
        if (tool_temp or 0) > 0 or (bed_temp or 0) > 0:
            for name in (_resolve_effective_printer_name(printer_name), outcome_printer_name(adapter)):
                if block := _emergency_latch_error("kiln temp", name):
                    click.echo(format_error(block["error"]["message"], json_mode=json_mode))
                    sys.exit(1)

        results: dict[str, Any] = {}
        if tool_temp is not None:
            if tool_temp < 0 or tool_temp > max_tool:
                click.echo(
                    format_error(
                        f"Hotend temperature {tool_temp}°C out of safe range "
                        f"(0-{max_tool:g}°C for this printer).",
                        json_mode=json_mode,
                    )
                )
                sys.exit(1)
            verdict = CommandVerdict.coerce(adapter.set_tool_temp(tool_temp), what="hotend target")
            results["tool_target"] = tool_temp
            results["tool"] = verdict.to_dict()
        if bed_temp is not None:
            if bed_temp < 0 or bed_temp > max_bed:
                click.echo(
                    format_error(
                        f"Bed temperature {bed_temp}°C out of safe range "
                        f"(0-{max_bed:g}°C for this printer).",
                        json_mode=json_mode,
                    )
                )
                sys.exit(1)
            verdict = CommandVerdict.coerce(adapter.set_bed_temp(bed_temp), what="bed target")
            results["bed_target"] = bed_temp
            results["bed"] = verdict.to_dict()

        click.echo(format_response("success", data=results, json_mode=json_mode))
    except click.ClickException:
        raise
    except PrinterError as exc:
        click.echo(
            format_error(
                f"Failed to set temperature: {_plain_words.said(exc)}. Verify the printer is online and idle.",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to set temperature: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


# ---------------------------------------------------------------------------
# fan / light / emergency-trip
#
# The three hardware controls that existed only over MCP.  They matter from a
# terminal for the same reason pause and cancel do: when `kiln serve` is wedged
# — common enough that serve_siblings.py exists to clean up after it — the
# operator still has a printer in front of them.  Each delegates to the server
# tool rather than the adapter, so the terms gate, the printer resolution and
# the refusal shapes stay identical across both doors.
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--node", default="part", help="Fan node (part, aux, chamber).")
@click.option("--percent", type=int, required=True, help="Fan speed, 0-100 (required: never defaulted).")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def fan(node: str, percent: int, json_mode: bool) -> None:
    """Set a printer fan's speed."""
    if percent < 0 or percent > 100:
        click.echo(
            format_error(
                f"Fan speed {percent}% out of range (0-100).",
                code="INVALID_ARGS",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    try:
        from kiln.server import set_fan as _set_fan

        result = _set_fan(node=node, percent=percent)
        if not result.get("success", False):
            click.echo(format_error(result.get("error", "Failed to set fan."), json_mode=json_mode))
            sys.exit(1)
        click.echo(format_response("success", data=result, json_mode=json_mode))
    except click.ClickException:
        raise
    except Exception as exc:
        click.echo(format_error(f"Failed to set fan: {_plain_words.said(exc)}", json_mode=json_mode))
        sys.exit(1)


@cli.command()
@click.option("--node", default="chamber_light", help="Light node (chamber_light, work_light).")
@click.option("--mode", required=True, help="on, off, or flashing where the machine supports it (required).")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def light(node: str, mode: str, json_mode: bool) -> None:
    """Turn a printer light on or off."""
    try:
        from kiln.server import set_printer_light as _set_light

        result = _set_light(node=node, mode=mode)
        if not result.get("success", False):
            click.echo(format_error(result.get("error", "Failed to set light."), json_mode=json_mode))
            sys.exit(1)
        click.echo(format_response("success", data=result, json_mode=json_mode))
    except click.ClickException:
        raise
    except Exception as exc:
        click.echo(format_error(f"Failed to set printer light: {_plain_words.said(exc)}", json_mode=json_mode))
        sys.exit(1)


@cli.group()
def filament() -> None:
    """Load, unload, purge, or wipe (purge doubles as the clog test).

    Each subcommand runs the same tool the MCP server exposes, so the
    safety gate — not mid-print, the printer's temperature ceiling, the
    spool's own window, the 170 °C cold-extrusion floor — is identical on
    both doors, as is the answer: what the printer could honestly report,
    not that a command was sent.
    """
    # These commands run the server's own tool functions in a bare CLI
    # process, so this door -- like the MCP server, the REST API and the
    # bridge -- resolves ``~/.kiln/config.yaml`` first.  Without it every
    # verb answered "No printer configured" on a configured machine.
    from kiln.server import ensure_runtime_config

    ensure_runtime_config()
    # This process is the whole server for the routine it runs: whatever
    # it switched on (a heater mid-wait, the cool-down's fan) settles on
    # the way out, a Ctrl-C included.  The MCP server registers the same
    # drain on its own shutdown path.
    import atexit

    from kiln.printers.routine_ledger import drain_at_exit

    atexit.register(drain_at_exit)


def _emit_filament_result(result: dict, json_mode: bool) -> None:
    if not result.get("success", False):
        err = result.get("error") or {}
        msg = err.get("message") if isinstance(err, dict) else str(err)
        detail = result.get("filament") or {}
        if not json_mode and detail.get("error_hint"):
            msg = f"{msg}\n  printer fault: {detail.get('error_code')} — {detail['error_hint']}"
        code = (err.get("code") if isinstance(err, dict) else None) or "ERROR"
        click.echo(format_error(msg or "Filament operation failed.", code=code, json_mode=json_mode))
        sys.exit(1)
    click.echo(format_response("success", data=result, json_mode=json_mode))
    _wait_for_cooldown(result, json_mode)


def _wait_for_cooldown(result: dict, json_mode: bool) -> None:
    """A served cool-down runs on from a thread; a one-shot process has to
    stay for it, or the fan-off leaves with the process.  A person is at
    the machine, and nothing here is timing the call, so this door waits
    (the MCP server answers and lets its own thread finish).  The wait is
    narrated on stderr so stdout stays the answer."""
    cooldown = (result.get("details") or {}).get("cooldown")
    if not isinstance(cooldown, dict) or cooldown.get("status") != "running":
        return
    from kiln.printers.routine_ledger import open_holds, wait_settled

    handoff = cooldown.get("handoff_c")
    timeout = float(cooldown.get("timeout_s") or 150.0)
    click.echo(
        f"Cooling: the part fan is on until the nozzle reads {handoff:g} °C; staying to turn it off ...",
        err=True,
    )
    wait_settled(timeout + 5.0)
    if any(label.startswith("part fan") for label in open_holds()):
        click.echo(
            f"The nozzle had not reached {handoff:g} °C within {timeout:g}s; the fan is left on. A running "
            "Kiln server turns it off once the nozzle has cooled; with none running, run `kiln fan --percent 0`.",
            err=True,
        )
    else:
        click.echo("Fan off.", err=True)


@filament.command("load")
@click.option("--slot", type=int, default=None, help="The printer's tray id (Bambu; unit B starts at 4, an AMS HT is 128+; see `kiln ams`). Omit for the external / single spool.")
@click.option("--material", default=None, help="Material name, e.g. PLA — picks a temperature when none is given.")
@click.option("--temp", "temperature", type=float, default=None, help="Hotend target (°C).")
@click.option("--length", "length_mm", type=float, default=None, help="Feed distance for generic G-code backends (mm).")
@click.option("--wait", "wait_seconds", type=float, default=None, help="Seconds to watch for the AMS to confirm.")
@click.option("--keep-hot", "keep_hot", is_flag=True, help="Leave the heater on afterwards (default: off).")
@click.option("--printer", "printer_name", default=None, help="Target printer name.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def filament_load(slot, material, temperature, length_mm, wait_seconds, keep_hot, printer_name, json_mode) -> None:
    """Feed filament to the nozzle."""
    try:
        from kiln.plugins.filament_handling_tools import load_filament as _load

        _emit_filament_result(
            _load(slot=slot, material=material, temperature=temperature, length_mm=length_mm,
                  wait_seconds=wait_seconds, keep_hot=keep_hot, printer_name=printer_name),
            json_mode,
        )
    except click.ClickException:
        raise
    except SystemExit:
        raise
    except Exception as exc:
        click.echo(format_error(f"Failed to load filament: {_plain_words.said(exc)}", json_mode=json_mode))
        sys.exit(1)


@filament.command("unload")
@click.option("--material", default=None, help="Material name, e.g. PLA.")
@click.option("--temp", "temperature", type=float, default=None, help="Hotend target (°C).")
@click.option("--length", "length_mm", type=float, default=None, help="Retract distance for generic G-code backends (mm).")
@click.option("--wait", "wait_seconds", type=float, default=None, help="Seconds to watch for the AMS to confirm.")
@click.option("--keep-hot", "keep_hot", is_flag=True, help="Leave the heater on afterwards (default: off).")
@click.option("--printer", "printer_name", default=None, help="Target printer name.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def filament_unload(material, temperature, length_mm, wait_seconds, keep_hot, printer_name, json_mode) -> None:
    """Pull filament out of the hotend."""
    try:
        from kiln.plugins.filament_handling_tools import unload_filament as _unload

        _emit_filament_result(
            _unload(material=material, temperature=temperature, length_mm=length_mm,
                    wait_seconds=wait_seconds, keep_hot=keep_hot, printer_name=printer_name),
            json_mode,
        )
    except click.ClickException:
        raise
    except SystemExit:
        raise
    except Exception as exc:
        click.echo(format_error(f"Failed to unload filament: {_plain_words.said(exc)}", json_mode=json_mode))
        sys.exit(1)


@filament.command("purge")
@click.option("--length", "length_mm", type=float, default=30.0, help="Extrusion length, 1-150 mm.")
@click.option("--material", default=None, help="Material name, e.g. PLA.")
@click.option("--temp", "temperature", type=float, default=None, help="Hotend target (°C).")
@click.option("--slot", type=int, default=None, help="AMS tray whose temperature window applies (Bambu).")
@click.option("--wait", "wait_seconds", type=float, default=None, help="Seconds to watch for a fault code after the purge.")
@click.option("--keep-hot", "keep_hot", is_flag=True, help="Leave the heater on afterwards (default: off).")
@click.option("--printer", "printer_name", default=None, help="Target printer name.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def filament_purge(length_mm, material, temperature, slot, wait_seconds, keep_hot, printer_name, json_mode) -> None:
    """Heat and extrude a short length — the clog test."""
    try:
        from kiln.plugins.filament_handling_tools import purge_filament as _purge

        _emit_filament_result(
            _purge(length_mm=length_mm, material=material, temperature=temperature, slot=slot,
                   wait_seconds=wait_seconds, keep_hot=keep_hot, printer_name=printer_name),
            json_mode,
        )
    except click.ClickException:
        raise
    except SystemExit:
        raise
    except Exception as exc:
        click.echo(format_error(f"Failed to purge filament: {_plain_words.said(exc)}", json_mode=json_mode))
        sys.exit(1)


@filament.command("wipe")
@click.option("--material", default=None, help="Material name, e.g. PLA — picks a temperature when none is given.")
@click.option("--temp", "temperature", type=float, default=None, help="Hotend target (°C).")
@click.option("--slot", type=int, default=None, help="AMS tray whose temperature window applies (Bambu).")
@click.option("--wait", "wait_seconds", type=float, default=None, help="Seconds to watch for a fault code after the wipe.")
@click.option("--keep-hot", "keep_hot", is_flag=True, help="Leave the heater on afterwards (default: off).")
@click.option("--plate-clear", "plate_clear", is_flag=True, help="You have looked: the plate is empty. Read on every call by a wipe whose plan presses the plate.")
@click.option("--step", type=int, default=None, help="Send only this step of the wipe's plan (1-based); the answer describes the next one.")
@click.option("--plan", "plan_only", is_flag=True, help="Describe the steps; send nothing.")
@click.option("--printer", "printer_name", default=None, help="Target printer name.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def filament_wipe(material, temperature, slot, wait_seconds, keep_hot, plate_clear, step, plan_only, printer_name, json_mode) -> None:
    """Clean the nozzle tip on the printer's own wipe pad (refused where Kiln has no verified position)."""
    try:
        from kiln.plugins.filament_handling_tools import wipe_nozzle as _wipe

        _the_persons_own_word(plate_clear)
        _emit_filament_result(
            _wipe(material=material, temperature=temperature, slot=slot,
                  wait_seconds=wait_seconds, keep_hot=keep_hot, plate_clear=plate_clear,
                  step=step, plan_only=plan_only, printer_name=printer_name),
            json_mode,
        )
    except click.ClickException:
        raise
    except SystemExit:
        raise
    except Exception as exc:
        click.echo(format_error(f"Failed to wipe the nozzle: {_plain_words.said(exc)}", json_mode=json_mode))
        sys.exit(1)


@cli.command("home")
@click.option("--axes", default="XYZ", show_default=True, help="Any of X, Y, Z.")
@click.option("--wait", "wait_seconds", type=float, default=None, help="Seconds to watch for a fault code afterwards.")
@click.option("--step", type=int, default=None, help="Send only this step (1-based); the answer describes the next one.")
@click.option("--plan", "plan_only", is_flag=True, help="Describe the steps; send nothing.")
@click.option("--plate-clear", "plate_clear", is_flag=True, help="You have looked: the plate is empty. Needed where Z homes onto the plate.")
@click.option("--printer", "printer_name", default=None, help="Target printer name.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def home_cmd(axes, wait_seconds, step, plan_only, plate_clear, printer_name, json_mode) -> None:
    """Home the print head — what the printer's own Home button does.

    Runs the same tool the MCP server exposes (home_axes): refused while a
    print runs or is paused; a vendor-cited sequence where Kiln has one for
    the model, the generic G28 and an honest "path unknown" elsewhere.
    """
    from kiln.server import ensure_runtime_config

    ensure_runtime_config()
    try:
        from kiln.plugins.homing_tools import home_axes as _home

        _the_persons_own_word(plate_clear)
        result = _home(axes=axes, wait_seconds=wait_seconds, step=step, plan_only=plan_only,
                       plate_clear=plate_clear, printer_name=printer_name)
        if not result.get("success", False):
            err = result.get("error") or {}
            msg = err.get("message") if isinstance(err, dict) else str(err)
            click.echo(format_error(msg or "Homing failed.", json_mode=json_mode))
            sys.exit(1)
        click.echo(format_response("success", data=result, json_mode=json_mode))
    except click.ClickException:
        raise
    except SystemExit:
        raise
    except Exception as exc:
        click.echo(format_error(f"Failed to home: {_plain_words.said(exc)}", json_mode=json_mode))
        sys.exit(1)


@cli.command("park")
@click.option("--wait", "wait_seconds", type=float, default=None, help="Seconds to watch for a fault code afterwards.")
@click.option("--step", type=int, default=None, help="Send only this step (1-based); the answer describes the next one.")
@click.option("--plan", "plan_only", is_flag=True, help="Describe the steps; send nothing.")
@click.option("--plate-clear", "plate_clear", is_flag=True, help="You have looked: the plate is empty. Lets a park cross a plate the record says holds a part, and records the plate as clear.")
@click.option("--printer", "printer_name", default=None, help="Target printer name.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def park_cmd(wait_seconds, step, plan_only, plate_clear, printer_name, json_mode) -> None:
    """Move the head somewhere safe, away from the plate — never a Z touch.

    Runs the same tool the MCP server exposes (park_head): raise, home X,
    travel to the model's own off-plate spot; the firmware's own X/Y home
    where Kiln has no vendor spot (Z is left alone on every machine whose
    Z home presses onto the plate). Needs a printer_model the catalog
    knows. Use --plan first, then --step 1, 2, ... with someone beside the
    machine.
    """
    from kiln.server import ensure_runtime_config

    ensure_runtime_config()
    try:
        from kiln.plugins.homing_tools import park_head as _park

        _the_persons_own_word(plate_clear)
        result = _park(wait_seconds=wait_seconds, step=step, plan_only=plan_only,
                       plate_clear=plate_clear, printer_name=printer_name)
        if not result.get("success", False):
            err = result.get("error") or {}
            msg = err.get("message") if isinstance(err, dict) else str(err)
            click.echo(format_error(msg or "Park failed.", json_mode=json_mode))
            sys.exit(1)
        click.echo(format_response("success", data=result, json_mode=json_mode))
    except click.ClickException:
        raise
    except SystemExit:
        raise
    except Exception as exc:
        click.echo(format_error(f"Failed to park: {_plain_words.said(exc)}", json_mode=json_mode))
        sys.exit(1)


def _the_persons_own_word(said: bool) -> None:
    """Note, for this command, whether a person at this terminal says the
    plate is clear.  The words of a command run with nobody at the terminal
    are not that."""
    from kiln import consent_windows, plate_state

    here = bool(said) and consent_windows.person_at_terminal()
    plate_state.note_plate_word_answer(plate_state.WORD_CONFIRMED if here else "")


@cli.group("plate")
def plate_group() -> None:
    """What is on the build plate, as Kiln records it (status, clear)."""


def _emit_plate_result(result: dict, json_mode: bool, *, failed: str) -> None:
    if not result.get("success", False):
        err = result.get("error") or {}
        msg = err.get("message") if isinstance(err, dict) else str(err)
        click.echo(format_error(msg or failed, json_mode=json_mode))
        sys.exit(1)
    click.echo(format_response("success", data=result, json_mode=json_mode))


@plate_group.command("status")
@click.option("--printer", "printer_name", default=None, help="Target printer name.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def plate_status_cmd(printer_name, json_mode) -> None:
    """Show what Kiln knows is on the plate — the same answer the plate_status tool gives.

    occupied: the file a print left there, since when, how tall (where Kiln
    could read it); clear: a person said so; unknown: no record. No printer
    round trip.
    """
    from kiln.server import ensure_runtime_config

    ensure_runtime_config()
    try:
        from kiln.plugins.homing_tools import run_plate

        _emit_plate_result(run_plate(printer_name=printer_name), json_mode,
                           failed="Could not read the plate record.")
    except click.ClickException:
        raise
    except SystemExit:
        raise
    except Exception as exc:
        click.echo(format_error(f"Failed to read the plate record: {_plain_words.said(exc)}", json_mode=json_mode))
        sys.exit(1)


@plate_group.command("clear")
@click.option("--note", default="", help="Anything worth writing down (what was removed, who looked).")
@click.option("--printer", "printer_name", default=None, help="Target printer name.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def plate_clear_cmd(note, printer_name, json_mode) -> None:
    """You have looked: the plate is empty. Record it.

    A person's statement, never an agent's. (In a chat, an assistant can
    pass on your own words that the bed is clear; that is recorded as
    passed on, not as said here.) The plate stays clear until the next print starts, so
    home and park stop asking whether a part stands in the head's row. A Z
    home that presses the nozzle onto the plate still asks every time
    (kiln home --plate-clear): the record cannot see a print started from
    the printer's own screen, and that press is the one motion it must not
    answer for.
    """
    from kiln.server import ensure_runtime_config

    ensure_runtime_config()
    try:
        from kiln.plugins.homing_tools import clear_plate

        _the_persons_own_word(True)
        _emit_plate_result(clear_plate(printer_name=printer_name, note=note), json_mode,
                           failed="The plate could not be recorded as clear.")
    except click.ClickException:
        raise
    except SystemExit:
        raise
    except Exception as exc:
        click.echo(format_error(f"Failed to record the plate as clear: {_plain_words.said(exc)}", json_mode=json_mode))
        sys.exit(1)


@cli.group("machine")
def machine() -> None:
    """Look after the machine itself: the maker's own repair and maintenance guides."""


@machine.command("repair-guide")
@click.argument("topic", default="")
@click.option("--code", "hms_code", default="", help="The fault code on the printer's screen (any separators).")
@click.option("--step", type=int, default=0, show_default=True, help="Serve only this step (0 = the maker's power-off warning); the answer names the next one.")
@click.option("--plan", "plan_only", is_flag=True, help="Show the header and the step titles; serve no step.")
@click.option("--power-off-confirmed", "power_off_confirmed", is_flag=True, help="You have powered the printer off and unplugged it. Required for every step from 1 on.")
@click.option("--printer-id", "printer_id", default="", help="Printer model id (e.g. bambu_a1_mini). Default: the named printer's declared printer_model.")
@click.option("--guide", default="", help="A guide's slug from a 'choices' answer, when a topic matches more than one of the maker's guides.")
@click.option("--printer", "printer_name", default=None, help="Target printer name.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def repair_guide_cmd(topic, hms_code, step, plan_only, power_off_confirmed, printer_id, guide, printer_name, json_mode) -> None:
    """Walk through the maker's own repair guide, one step at a time.

    Runs the same tool the MCP server exposes (repair_guide): the maker's
    power-off warning first, then the maker's numbered steps in the maker's
    words with the maker's picture (as a URL, attributed). TOPIC is what to
    repair (cutter, nozzle, hotend, ...) or the fault code itself. Use
    --plan first, then --step 0, then --step 1, 2, ... with
    --power-off-confirmed once the printer is off. Where the maker publishes
    no guide Kiln can step through, it says so and links the maker's index.
    """
    from kiln.server import ensure_runtime_config

    ensure_runtime_config()
    try:
        from kiln.plugins.repair_guide_tools import repair_guide as _repair

        result = _repair(printer_id=printer_id, topic=topic, hms_code=hms_code, step=step,
                         plan_only=plan_only, power_off_confirmed=power_off_confirmed,
                         printer_name=printer_name or "", guide=guide)
        if not result.get("success", False):
            err = result.get("error") or {}
            msg = err.get("message") if isinstance(err, dict) else str(err)
            click.echo(format_error(msg or "No guide.", json_mode=json_mode))
            sys.exit(1)
        click.echo(format_response("success", data=result, json_mode=json_mode))
    except click.ClickException:
        raise
    except SystemExit:
        raise
    except Exception as exc:
        click.echo(format_error(f"Failed to read the repair guide: {_plain_words.said(exc)}", json_mode=json_mode))
        sys.exit(1)


@machine.command("repair")
@click.argument("machine_name")
@click.argument("status", required=False, default=None,
                type=click.Choice(list(_REPAIR_STATUSES), case_sensitive=False))
@click.option("--kind", default=None, type=click.Choice(list(_REPAIR_KINDS), case_sensitive=False),
              help="What was repaired. Required for done; optional for needed.")
@click.option("--note", default=None, help="What you did, in your own words (kept on this computer).")
@click.option("--when", default=None, help="When it happened, ISO 8601 (2026-10-20T14:00). Default: now. A repair may be dated up to 30 days back, never ahead.")
@click.option("--same-as", "same_as", default=None, metavar="QUESTION_ID",
              help="Answer your account's question: this printer IS the one marked from another computer.")
@click.option("--different-from", "different_from", default=None, metavar="QUESTION_ID",
              help="Answer your account's question: this printer is NOT that one (never asked again).")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def machine_repair_cmd(machine_name: str, status: str | None, kind: str | None, note: str | None,
                       when: str | None, same_as: str | None, different_from: str | None, json_mode: bool) -> None:
    """Mark a printer as needing repair, or as repaired.

    Runs the same tool the MCP server exposes (set_machine_repair). NEEDED
    takes the printer out of service until it is marked DONE: no queued
    job, standing-window or always-allow print starts on it, a new job for
    it is not queued, and routing skips it. A print you start on it
    yourself still runs, with a warning. DONE records the
    repair (--kind says what was done) and from then on Kiln judges the
    printer by its next prints; earlier ones stop counting against it,
    and nothing is deleted. CLEAR takes back the latest mark.

    Signed in, a mark follows the printer to your Kiln account and your
    other computers. When the account asks whether a printer marked from
    another computer is this one, answer with --same-as or
    --different-from and the question's id, with no status.
    """
    from kiln.server import ensure_runtime_config

    if not machine_name.strip():
        click.echo(format_error(
            "The printer name given is empty, so nothing was recorded. Name the printer the repair is about.",
            code="INVALID_ARGS", json_mode=json_mode))
        sys.exit(1)
    ensure_runtime_config()
    try:
        from kiln.cli.config import configured_printer_name
        from kiln.machine_repairs import RepairRefused, answer_identity, mark

        # A terminal starts with no printer in reach; the saved one named here is put there first.
        machine_name = configured_printer_name(machine_name) or machine_name
        _reach_saved_printers({machine_name: machine_name})
        try:
            if same_as or different_from:
                if (same_as and different_from) or status:
                    click.echo(format_error(
                        "Answer one question at a time, with no status: --same-as or --different-from.",
                        code="REPAIR_ANSWER_AMBIGUOUS", json_mode=json_mode))
                    sys.exit(1)
                result = answer_identity(machine_name, same_as or different_from, same=bool(same_as))
            elif not status:
                click.echo(format_error(
                    "STATUS is needed, done or clear; or answer a question with --same-as / --different-from.",
                    code="REPAIR_STATUS_UNKNOWN", json_mode=json_mode))
                sys.exit(1)
            else:
                result = mark(machine_name, status, kind=kind, note=note, when=when)
                try:
                    from kiln.auth_session import resolve_api_bearer

                    if resolve_api_bearer().token:
                        from kiln.machine_repair_courier import _ACCOUNT_REPLY_WAIT_S, sync

                        synced = sync(timeout=_ACCOUNT_REPLY_WAIT_S)
                        result["account"] = {k: v for k, v in synced.items() if k != "questions"}
                        if synced.get("questions"):
                            result["questions"] = synced["questions"]
                except Exception as exc:  # noqa: BLE001 -- the account is a copy; the record is here
                    result["account"] = {"synced": False, "why": "not_reached", "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
        except RepairRefused as exc:
            click.echo(format_error(exc.message, code=exc.code, json_mode=json_mode))
            sys.exit(1)
        click.echo(format_response("success", data=result, json_mode=json_mode))
    except click.ClickException:
        raise
    except SystemExit:
        raise
    except Exception as exc:
        click.echo(format_error(f"Failed to record the printer's repair: {_plain_words.said(exc)}", json_mode=json_mode))
        sys.exit(1)


@cli.command("emergency-trip")
@click.argument("printer_name")
@click.option("--input", "input_name", default="external_button", help="Which input tripped.")
@click.option("--token", default=None, help="Shared secret, when the input is configured to require one.")
@click.option("--note", default=None, help="Optional operator note for the audit trail.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def emergency_trip_cmd(
    printer_name: str,
    input_name: str,
    token: str | None,
    note: str | None,
    json_mode: bool,
) -> None:
    """Report a hardware emergency input (e.g. a physical button) as tripped.

    Stops the printer.  Exits 1, and says to stop it at the machine, when the
    printer did not confirm it.
    """
    _refuse_a_blank_name(printer_name, json_mode)
    sending = False
    try:
        from kiln.cli.config import configured_printer_name
        from kiln.emergency import get_emergency_coordinator
        from kiln.server import emergency_trip_input as _trip

        printer_name = configured_printer_name(printer_name) or printer_name
        with _heads_up_when_slow(printer_name):
            left_out = _reach_saved_printers({printer_name: _saved_for_a_stop(printer_name)})
            sending = True
            result = _trip(
                printer_name=printer_name,
                input_name=input_name,
                token=token,
                note=note,
            )
        if (record := result.get("emergency_stop")) is None:  # refused, with no stop sent
            refused = result.get("error") or {}
            if not isinstance(refused, dict):
                refused = {"message": str(refused)}
            click.echo(format_error(
                refused.get("message") or "Kiln couldn't carry out the emergency stop.",
                code=refused.get("code") or result.get("code"), json_mode=json_mode,
            ))
            sys.exit(1)
        missed = [] if record.get("success") else [record.get("printer_id") or printer_name]
        held = {m for m in missed if get_emergency_coordinator().is_stopped(m)}
        _say_the_stop(result, missed, json_mode, held=held, left_out=left_out)
    except click.ClickException:
        raise
    except Exception as exc:
        _say_a_stop_failed(exc, sending, json_mode)


# ---------------------------------------------------------------------------
# gcode
# ---------------------------------------------------------------------------


@cli.command()
@click.argument("commands", nargs=-1, required=True)
@click.option(
    "--past-the-melt-limit", "past_the_melt_limit", is_flag=True,
    help="Send a speed-up (M220) as written even past what the nozzle can melt, this once.",
)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def gcode(ctx: click.Context, commands: tuple, past_the_melt_limit: bool, json_mode: bool) -> None:
    """Send raw G-code commands to the printer.

    Commands are validated before sending.  Pass multiple commands as
    separate arguments or as a single newline-separated string.
    """
    from kiln.gcode import validate_commands

    try:
        adapter = _get_adapter_from_ctx(ctx)

        cmd_list = list(commands)
        # The saved printer's own limits and firmware rules, as the agent's
        # door judges a command; with no model saved, the floor the
        # temperature commands hold an unidentified printer to.
        model = _saved_printer_model(ctx.obj.get("printer"))
        validation = validate_commands(cmd_list, model or None, printer=adapter)

        if not validation.valid:
            data = {
                "blocked": validation.blocked_commands,
                "errors": validation.errors,
            }
            click.echo(
                format_error(
                    "G-code blocked by safety validator: " + "; ".join(validation.errors),
                    code=validation.code,
                    json_mode=json_mode,
                )
            )
            sys.exit(1)

        from kiln import live_speed_floor

        with live_speed_floor.collect() as floor, live_speed_floor.past_the_melt_limit(past_the_melt_limit):
            adapter.send_gcode(validation.commands)
        sent = live_speed_floor.guarded_lines(list(validation.commands), floor)

        data = {
            "commands_sent": sent,
            "count": len(validation.commands),
        }
        if validation.warnings:
            data["warnings"] = validation.warnings
        live_speed_floor.reply(
            data, floor, changed=live_speed_floor.changes_speed(validation.commands), door=live_speed_floor.TERMINAL,
        )

        click.echo(format_response("success", data=data, json_mode=json_mode))
    except click.ClickException:
        raise
    except PrinterError as exc:
        click.echo(
            format_error(
                f"Failed to send G-code: {_plain_words.said(exc)}. Verify the printer is online and ready.",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to send G-code: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


# ---------------------------------------------------------------------------
# printers / use
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def printers(json_mode: bool) -> None:
    """List configured printers."""
    result = _list_printers()
    click.echo(format_printers(result, json_mode=json_mode))
    if not json_mode:
        from kiln.saved_as_default import listing

        for note in listing("terminal")["notes"]:
            click.echo(note)


@cli.command()
@click.argument("name")
def use(name: str) -> None:
    """Set the active printer."""
    try:
        set_active_printer(name)
        click.echo(f"Active printer set to '{name}'.")
    except ValueError as exc:
        raise click.ClickException(_plain_words.sentence(exc)) from exc


@cli.command("set-model")
@click.argument("model", required=False)
@click.option(
    "--from-file",
    "slicer_file",
    type=click.Path(dir_okay=False),
    help="Read the model from a project saved in Bambu Studio, OrcaSlicer or PrusaSlicer.",
)
@click.option("--printer", "printer_name", help="The saved printer to set (default: the active one).")
@click.option("--make", "printer_make", help="Who makes the printer, for a model Kiln does not list (e.g. Prusa).")
@click.option(
    "--replace",
    is_flag=True,
    help="Change a printer that already has a different model, or take a newer file's bed.",
)
@click.option(
    "--bed",
    "bed",
    help="The bed size its maker publishes, XxYxZ in mm, for a printer Kiln does not list (e.g. 250x220x270).",
)
@click.option("--bed-source", "bed_source", help="Where that bed size came from: the maker's page or manual.")
@click.option(
    "--owner-says-so",
    "owner_says_so",
    is_flag=True,
    help="It is this model although its serial number names another (or a maker's upgrade kit is fitted). "
    "You confirm at this terminal.",
)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def set_model(
    model: str | None,
    slicer_file: str | None,
    printer_name: str | None,
    printer_make: str | None,
    replace: bool,
    bed: str | None,
    bed_source: str | None,
    owner_says_so: bool,
    json_mode: bool,
) -> None:
    """Tell Kiln which printer model a saved printer is.

    Name the MODEL ("Bambu Lab A1", "MK4"), or pass --from-file with a
    project saved from your slicer.  Kiln checks prints against that
    model's bed and temperature limits; with no model set, it cannot.

    A printer outside Kiln's catalog is recorded with its --make under
    Kiln's generic limits; from its slicer file Kiln also saves its bed,
    and --bed with --bed-source records the bed its maker publishes.
    """
    from kiln.printer_setup import set_printer_model

    bed_mm: list[float] | str | None = None
    if bed is not None:
        parts = [p for p in re.split(r"[x×*, ]+", bed.strip().lower()) if p]
        try:
            bed_mm = [float(p) for p in parts]
        except ValueError:
            bed_mm = bed  # the door words the refusal
    def _call(said_by: dict | None = None) -> dict:
        return set_printer_model(
            model, printer_make=printer_make, slicer_file=slicer_file, printer_name=printer_name, replace=replace,
            # A person typing the size and its source at a terminal is the yes.
            bed_mm=bed_mm, bed_source=bed_source, bed_confirmed=bed is not None,
            owner_says_so=owner_says_so, said_by=said_by,
        )

    result = _call()
    if result.get("code") == "OWNER_MUST_SAY_SO":
        result = _owner_says_so_at_terminal(result, _call)
    if json_mode:
        click.echo(json.dumps(result, indent=2))
        if not result["success"]:
            sys.exit(1)
        return
    if not result["success"]:
        raise click.ClickException(result["error"])
    click.echo(result["message"])


def _owner_says_so_at_terminal(result: dict, call: Any) -> dict:
    """The owner's statement *result* asks for, taken from a person at this
    terminal who reads it and types the printer's name -- the proof
    ``kiln consent window --always`` takes.  Anything else records nothing."""
    from kiln.consent_windows import person_at_terminal
    from kiln.print_consent import SOURCE_TERMINAL
    from kiln.printer_setup import person_said

    target = str(result.get("printer") or "")
    if not person_at_terminal():
        return {**result, "error": (
            f"Only {target}'s owner can say this, at a terminal: {result.get('question')}.  Nothing was changed."
        )}
    click.echo(f"You are about to record that {result.get('question')}.")
    click.echo("Kiln will then plan this printer's moves and check its prints as that model.")
    typed = click.prompt(f"Type the printer's name ({target}) to record it", default="", show_default=False)
    if typed.strip().lower() != target.strip().lower():
        return {**result, "error": "That is not this printer's name; nothing was recorded."}
    return call(person_said(SOURCE_TERMINAL))


@cli.command("remove")
@click.argument("name")
def remove(name: str) -> None:
    """Remove a saved printer from the config."""
    try:
        remove_printer(name)
        click.echo(f"Removed printer '{name}'.")
    except ValueError as exc:
        raise click.ClickException(_plain_words.sentence(exc)) from exc


@cli.command("rename-printer")
@click.argument("name")
@click.argument("new_name")
@click.option(
    "--account-only",
    "account_only",
    is_flag=True,
    help="Only move the records your Kiln account keeps under NAME (after a rename made while signed out).",
)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def rename_printer_cmd(name: str, new_name: str, account_only: bool, json_mode: bool) -> None:
    """Rename a saved printer; its history, settings and permissions follow.

    Refused while the printer is printing, when the new name is taken, or
    when the new name carries the printer's address, serial or a code (a
    clean name is suggested).  The machine itself is untouched.
    """
    from kiln.printer_rename import RenameRefused
    from kiln.printer_rename import rename_printer as _rename

    try:
        if account_only:
            from kiln.printer_rename import rename_on_account_only

            result = rename_on_account_only(name, new_name)
        else:
            result = _rename(name, new_name, source="person")
    except RenameRefused as refused:
        if json_mode:
            click.echo(json.dumps({"status": "error", "error": refused.to_dict()}, indent=2))
            sys.exit(1)
        raise click.ClickException(refused.message) from None
    if json_mode:
        click.echo(json.dumps({"status": "success", "data": result}, indent=2))
        return
    click.echo(result["message"])
    account = (result.get("permissions") or {}).get("account")
    if account:
        click.echo(account)


# ---------------------------------------------------------------------------
# slice
# ---------------------------------------------------------------------------


def _echo_ironing_notes(result: Any) -> None:
    """Kiln's notes on a slice that irons, one line each, as every command
    that slices prints them."""
    ironing = getattr(result, "ironing", None)
    if not isinstance(ironing, dict):
        return
    for line in [*(ironing.get("says") or []), ironing.get("upgrade_hint"), ironing.get("not_read")]:
        if isinstance(line, str) and line.strip():
            click.echo(f"Ironing: {line.strip()}")


@cli.command()
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output-dir", "-o", default=None, help="Output directory (default: system temp dir).")
@click.option("--output-name", default=None, help="Override output file name.")
@click.option("--profile", "-P", default=None, type=click.Path(), help="Slicer profile file (.ini/.json).")
@click.option(
    "--printer-id", default=None, help="Printer model ID for bundled profile auto-selection (e.g. prusa_mini)."
)
@_slicer_option
@click.option(
    "--material",
    "-m",
    default=None,
    type=click.Choice(_MATERIAL_CHOICES),
    help=(
        "Material type — sets the slice's temperatures, melt rate and cooling, and what the "
        "print is weighed as (defaults to the loaded material, then PLA)."
    ),
)
@click.option(
    "--support-mode",
    default="auto",
    show_default=True,
    type=click.Choice(_SUPPORT_MODE_CHOICES),
    help=(
        "Supports: auto (the slice reads the part and adds build-plate-only supports "
        "when it needs them), off, minimal (build-plate only), or aggressive."
    ),
)
@click.option("--print-after", is_flag=True, help="Upload and start printing after slicing.")
@click.option(
    "--skip-validation", is_flag=True,
    help="With --print-after, print without Kiln's pre-print check of the model.",
)
@click.option(
    "--preview-token", "preview_token", default=None,
    help="Preview sign-off token from issue_preview_token for INPUT_FILE. Required with --print-after.",
)
@click.option(
    "--copies", "-c", default=1, type=click.IntRange(1, 50),
    help="Number of copies to arrange on the plate (1-20, default 1; up to 50 with --fill).",
)
@click.option("--spacing", default=10.0, type=float, help="Gap between copies in mm (default 10).")
@click.option(
    "--fill", is_flag=True,
    help=(
        "With --copies N: place as many copies as fit on the plate as it stands, up to N, "
        "beside anything already there."
    ),
)
@click.option("--use-ams/--no-ams", default=None, help="Enable AMS filament feeding (Bambu). Default: auto-detect.")
@click.option(
    "--ams-mapping",
    type=str,
    default=None,
    help=(
        "The AMS tray per copy by the printer's tray id, comma-separated (e.g. '0,1,2'; "
        "unit B starts at 4). When --copies matches the number of trays, each copy prints "
        "in a different color. Implies --use-ams."
    ),
)
@click.option(
    "--placement",
    default=None,
    help=(
        "Where the part goes when the plate still holds the last print: '[x, y]' in mm, "
        "a region such as front-left or center, or 'keep'. Omitted, the part is sliced for an "
        "empty bed and the result says what Kiln's record of the plate holds; with --print-after, "
        "an occupied plate refuses and lists the spots that would work."
    ),
)
@click.option(
    "--plate", "plate_number", default=None, type=click.IntRange(min=1),
    help=(
        "Which plate to slice of a slicer project that holds several (1 for the first). "
        "Such a project with no plate named is refused, and the refusal lists its plates."
    ),
)
@click.option(
    "--speed-by-height", "speed_by_height", default=None,
    help=(
        "Your own speeds for height ranges of the part, as JSON: "
        '\'[{"from_mm": 0, "to_mm": 6, "percent": 50}, {"from_mm": 6, "speed_mm_s": 120}]\'. '
        "Heights are mm up from the plate; to_mm left out means to the top. Your slicer applies "
        "them, the sliced file is read back, and a range it did not apply refuses the slice. "
        'Or "kiln" to have Kiln choose them from the part\'s shape (Kiln Pro).'
    ),
)
@click.option(
    "--mixed-nozzle-experiment", "mixed_nozzle_experiment", is_flag=True,
    help=(
        "The person says yes, for this print, to slicing for nozzles of different sizes at once, "
        "an experiment and a slice otherwise refused. Only on their yes, each time."
    ),
)
@click.option(
    "--soft-nozzle-confirmed", "soft_nozzle_confirmed", is_flag=True,
    help=(
        "The owner says to print anyway an abrasive filament through a nozzle on record "
        "that is not wear-resistant, a slice otherwise refused. Only on their word."
    ),
)
@click.option(
    "--filament-map", "filament_map", default=None,
    help=(
        "For a printer with more than one nozzle: the nozzle (1 for the first) each filament "
        "prints from, comma-separated in filament order (e.g. '2,1')."
    ),
)
@click.option(
    "--swap-spools", "swap_spools", is_flag=True,
    help=(
        "For a file of several filaments on a printer that holds one spool: slice it in one filament "
        "with stops to change the spool at the heights Kiln's servers plan. Someone has to be at the "
        "printer for each stop."
    ),
)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def slice(
    ctx: click.Context,
    input_file: str,
    output_dir: str | None,
    output_name: str | None,
    profile: str | None,
    printer_id: str | None,
    slicer: str | None,
    material: str | None,
    support_mode: str,
    print_after: bool,
    skip_validation: bool,
    preview_token: str | None,
    copies: int,
    spacing: float,
    fill: bool,
    use_ams: bool | None,
    ams_mapping: str | None,
    placement: str | None,
    plate_number: int | None,
    soft_nozzle_confirmed: bool,
    speed_by_height: str | None,
    mixed_nozzle_experiment: bool,
    filament_map: str | None,
    swap_spools: bool,
    json_mode: bool,
) -> None:
    """Slice a 3D model (STL/3MF/STEP/OBJ/GLB) to G-code.

    Slices with your default slicer (see kiln slicer), or the one --slicer
    names: PrusaSlicer, OrcaSlicer, Bambu Studio or Creality Print.

    \b
    A GLB or glTF with several material colors prints in them, one filament
    for each.

    \b
    With --copies N, arranges N copies on one build plate using
    PrusaSlicer's --duplicate flag (or STL mesh duplication as fallback).

    \b
    \b
    With --copies N --fill, places as many copies of an STL as fit on the
    plate as it stands, up to N, beside anything already there.

    \b
    With --copies N --ams-mapping A,B,C (N values), each copy prints in a
    different AMS color.  Kiln builds a multi-body 3MF, slices with multi-
    material settings, and wraps tool changes for Bambu AMS compatibility.

    With --print-after, the sliced G-code is uploaded and printing starts
    immediately.
    """
    if fill and copies < 2:
        raise click.UsageError("--fill needs --copies N")
    if fill and ams_mapping is not None:
        raise click.UsageError("--fill does not combine with --ams-mapping")
    if swap_spools and (ams_mapping is not None or copies > 1):
        raise click.UsageError("--swap-spools does not combine with --copies or --ams-mapping")
    if copies > 20 and not fill:
        raise click.UsageError("--copies above 20 needs --fill")
    if plate_number is not None and print_after:
        raise click.UsageError(
            "--plate does not combine with --print-after: slice the plate, then print the file that slice names"
        )
    slicer = _slicer_or_exit(slicer, json_mode=json_mode)
    # An OBJ that carries material colors is sliced as one shape: say so,
    # beside the output rather than in it.  A glTF is sliced in its colors,
    # and the slice's own message says so.
    from kiln.colored_model import GLTF_TYPES, colors_sentence

    if os.path.splitext(input_file)[1].lower() not in GLTF_TYPES and (seen_colors := colors_sentence(input_file)):
        click.echo(seen_colors, err=True)
    # A project of several plates is sliced one plate at a time: the plate
    # named is taken out as a file of its own before anything reads the
    # model, so the plan, the checks and the slicer all meet that plate.
    from kiln.slicer import ProjectPlateError, say_copies_are_one_mesh, say_project_plate, take_project_plate

    try:
        taken_plate = take_project_plate(input_file, plate_number, None)
    except ProjectPlateError as exc:
        click.echo(format_error(str(exc), code=exc.code, json_mode=json_mode))
        sys.exit(1)
    if taken_plate is not None:
        input_file = taken_plate.path
    if print_after:
        in_colors = ams_mapping is not None and len([n for n in ams_mapping.split(",") if n.strip()]) == copies
        counted = (1, 1) if copies < 2 else (1 if fill else copies, copies)
        # Gated on the model the person can preview, before the slicer
        # runs; the clearance covers the slice made from it by lineage.
        window = cli_gate(
            "kiln slice --print-after", input_file, preview_token,
            printer_name=ctx.obj.get("printer"), json_mode=json_mode, material=material,
            spools={
                "use_ams": True if ams_mapping is not None else use_ams,
                "ams_mapping": f"[{ams_mapping.strip().strip(',')}]" if ams_mapping else None,
            },
            # Copies in a color each are sliced as the part itself, not a plate of it.
            copies=(1, 1) if in_colors else counted, says=counted,
        )
    else:
        window = None
    from kiln.slicer import SlicerError, SlicerNotFoundError, owner_asks

    try:
        plan = _resolve_slice_plan(
            ctx,
            input_file=input_file,
            profile=profile,
            printer_id=printer_id,
            material=material,
            support_mode=support_mode,
        )

        extra_args = plan["extra_args"] or []

        if print_after and not skip_validation:
            input_file = _cli_print_gate(
                input_file, plan, json_mode=json_mode,
                bypass="Re-run with --skip-validation to print it without the check.",
            )

        # Parse --ams-mapping if provided
        parsed_ams_mapping: list[int] | None = None
        if ams_mapping is not None:
            try:
                parsed_ams_mapping = [int(x.strip()) for x in ams_mapping.split(",") if x.strip()]
            except ValueError:
                click.echo(
                    format_error(
                        f"Invalid --ams-mapping value: {ams_mapping!r}. "
                        "Expected comma-separated integers (e.g. '0,1,2').",
                        code="INVALID_AMS_MAPPING",
                        json_mode=json_mode,
                    )
                )
                sys.exit(1)

        # Detect multicolor mode: copies > 1 AND ams_mapping has same count
        multicolor_mode = (
            copies > 1
            and parsed_ams_mapping is not None
            and len(parsed_ams_mapping) == copies
        )

        if multicolor_mode and speed_by_height:
            click.echo(
                format_error(
                    "--speed-by-height is not put into a plate of copies in different colors. "
                    "Slice it without --ams-mapping, or without --speed-by-height.",
                    code="SPEED_BY_HEIGHT_REFUSED",
                    json_mode=json_mode,
                )
            )
            sys.exit(1)

        # Multi-copy: use PrusaSlicer --duplicate or STL mesh duplication
        actual_input = input_file
        copy_strategy = None

        placement_info: dict[str, Any] = {"plate": "unknown"}
        if multicolor_mode:
            # Multi-color copies: slice each copy individually and merge with
            # T commands -- through the same gate as every other slice, so a
            # plate that still holds the last print refuses this path too.
            from kiln.slicer import slice_multicolor_copies

            if not json_mode:
                click.echo(f"Slicing multi-color plate: {copies} copies, each a different AMS color...")

            result, placement_info = _cli_placed_slice(
                ctx, input_file, plan=plan, placement=placement, json_mode=json_mode,
                starts_nothing=not print_after,
                slicer=lambda path, **kw: slice_multicolor_copies(path, copies, spacing_mm=spacing, **kw),
                **owner_asks(soft_nozzle_confirmed),
                slicer_path=slicer,
                extra_args=extra_args or None,
                output_dir=output_dir,
                material=plan.get("declared_material"),
                loaded_material=plan.get("loaded_material"),
                loaded_determined_by=plan.get("loaded_determined_by") or "observed",
            )
            copy_strategy = "multicolor_merge"

        elif copies > 1 and fill:
            # The plate gate lays the copies (as many as fit, beside anything
            # already there); the slicer is handed one merged part.
            copy_strategy = "fill"
        elif copies > 1:
            from kiln.slicer import find_slicer, supports_duplicate_flag

            slicer_info = find_slicer(slicer)

            if supports_duplicate_flag(slicer_info):
                extra_args.extend(["--duplicate", str(copies), "--duplicate-distance", str(spacing)])
                copy_strategy = "prusaslicer_duplicate"
            else:
                # Fallback: STL mesh duplication for OrcaSlicer etc.
                from kiln.auto_orient import duplicate_stl_on_plate

                actual_input = duplicate_stl_on_plate(
                    input_file,
                    copies,
                    spacing_mm=spacing,
                )
                copy_strategy = "stl_mesh_duplication"

        if not multicolor_mode:
            # The plate may still hold the last print: same shared step as
            # the slice tools, same sentence, and the sliced file is checked
            # once more before it is reported or uploaded.
            fill_kwargs: dict[str, Any] = {"copies": copies, "spacing_mm": spacing} if fill else {}
            result, placement_info = _cli_placed_slice(
                ctx, actual_input, plan=plan, placement=placement, json_mode=json_mode,
                starts_nothing=not print_after,
                **fill_kwargs,
                **owner_asks(
                    soft_nozzle_confirmed, filament_map, mixed_nozzle_experiment, speed_by_height=speed_by_height,
                    swap_spools=swap_spools,
                ),
                output_dir=output_dir,
                output_name=output_name,
                slicer_path=slicer,
                extra_args=extra_args or None,
                material=plan.get("declared_material"),
                loaded_material=plan.get("loaded_material"),
                loaded_determined_by=plan.get("loaded_determined_by") or "observed",
                trays=[] if use_ams is False else parsed_ams_mapping or None,
            )

        say_project_plate(result, taken_plate)
        if copy_strategy == "stl_mesh_duplication":
            say_copies_are_one_mesh(result, input_file)

        if not print_after:
            if json_mode:
                import json as _json

                payload = result.to_dict()
                if plan["printer_id"]:
                    payload["printer_id"] = plan["printer_id"]
                if plan["profile_path"]:
                    payload["profile_path"] = plan["profile_path"]
                payload["material"] = plan["material"]
                from kiln.plugins.slicer_tools import _attach_placement

                _attach_placement(payload, placement_info)
                payload["support_mode"] = support_mode
                support_style, support_reason = _supports_said(plan, result)
                if support_style:
                    payload["support_style"] = support_style
                if support_reason:
                    payload["support_reason"] = support_reason
                if copies > 1:
                    # A fill's own count (wanted / placed) rides as ``copies``
                    # from the placement info; otherwise the number asked for.
                    payload.setdefault("copies", copies)
                    payload["spacing_mm"] = spacing
                    payload["copy_strategy"] = copy_strategy
                click.echo(_json.dumps({"status": "success", "data": payload}, indent=2))
            else:
                click.echo(result.message)
                plate_note = getattr(result, "plate_note", None)
                if plate_note and plate_note not in (result.message or ""):
                    click.echo(f"Plate: {plate_note}")
                click.echo(f"Output: {result.output_path}")
                click.echo(f"Material: {plan['material']}")
                if placement_info.get("approval_note"):
                    click.echo(f"Placement: {placement_info['approval_note']}")
                if getattr(result, "filament", None) is not None:
                    click.echo(f"Weighed as: {result.filament.note}")
                if getattr(result, "nozzle", None):
                    click.echo(f"Nozzle: {result.nozzle['note']}")
                _echo_ironing_notes(result)
                filled = placement_info.get("fill") if isinstance(placement_info, dict) else None
                if isinstance(filled, dict):
                    click.echo(f"Placed {filled.get('placed')} of {filled.get('wanted')} copies")
                elif copies > 1:
                    click.echo(f"Copies: {copies} (strategy: {copy_strategy}, spacing: {spacing}mm)")
                if plan["printer_id"]:
                    click.echo(f"Profile: {plan['printer_id']}")
                _echo_supports(plan, result)
            return

        # --print-after: wrap for Bambu if needed, upload, and start
        adapter = _adapter_to_print(ctx, json_mode=json_mode)
        from kiln.printers.bambu import BambuAdapter as _BambuAdapter

        if not isinstance(adapter, _BambuAdapter) and (
            use_ams is not None or parsed_ams_mapping is not None
        ):
            # The slot map is a Bambu instruction: at any other printer,
            # refuse before upload and keep the sliced file.
            click.echo(
                format_error(
                    _ams_flags_unsupported_message(adapter)
                    + f" The sliced file is at {result.output_path}.",
                    code="AMS_UNSUPPORTED_ON_PRINTER",
                    json_mode=json_mode,
                )
            )
            sys.exit(1)
        if not json_mode:
            click.echo(result.message)
            filled = placement_info.get("fill") if isinstance(placement_info, dict) else None
            if isinstance(filled, dict):
                click.echo(f"Placed {filled.get('placed')} of {filled.get('wanted')} copies")
                rest = int(filled.get("wanted") or 0) - int(filled.get("placed") or 0)
                if rest > 0:
                    # This command prints one plate and exits; the queue that
                    # prints plate after plate is the running Kiln's
                    # (multi_copy_print), so the way on is said, not implied.
                    click.echo(
                        f"The other {rest}: when these are done, clear the plate (kiln plate clear) and run this "
                        f"again with --copies {rest}, or ask your assistant to print them and Kiln queues them "
                        "plate by plate."
                    )

        # Bambu printers need gcode wrapped in a 3MF with proprietary
        # start/end sequences.  For multi-color, this also wraps T commands
        # in M620/M621 AMS load blocks.
        upload_path = result.output_path
        from kiln.printers.bambu import BambuAdapter

        if isinstance(adapter, BambuAdapter) and upload_path.endswith(".gcode"):
            try:
                wrap_kwargs: dict[str, Any] = {}
                if multicolor_mode and parsed_ams_mapping:
                    wrap_kwargs["num_filaments"] = copies
                    # Each copy's filament is the color its tray holds, read
                    # from the printer; a tray it does not report is plain
                    # gray, never a color nobody chose.
                    wrap_kwargs["filament_colors"] = _tray_colors_for(adapter, parsed_ams_mapping[:copies])
                quiet_plan = placement_info.get("quiet_start") if isinstance(placement_info, dict) else None
                lift_floor = placement_info.get("lift_floor_mm") if isinstance(placement_info, dict) else None
                if quiet_plan is not None:
                    wrap_kwargs["quiet_start"] = quiet_plan
                if lift_floor is not None:
                    wrap_kwargs["lift_floor_mm"] = lift_floor
                if not json_mode:
                    if quiet_plan is not None:
                        click.echo("Wrapping gcode as a Bambu 3MF that starts the quiet way beside what is on the plate...")
                    elif multicolor_mode:
                        click.echo("Wrapping gcode as multi-color Bambu 3MF...")
                    else:
                        click.echo("Wrapping gcode as Bambu 3MF...")
                upload_path = adapter.wrap_gcode_as_3mf(upload_path, **wrap_kwargs)
                if not json_mode:
                    click.echo(f"Bambu 3MF: {upload_path}")
            except Exception as exc:
                from kiln.printers.upload_prep import never_sent_raw

                if never_sent_raw(exc):
                    click.echo(format_error(str(exc), code=exc.code, json_mode=json_mode))
                    sys.exit(1)
                if wrap_kwargs.get("quiet_start") is not None or wrap_kwargs.get("lift_floor_mm") is not None:
                    # A raw file would carry no plan and no floor onto the
                    # occupied plate.  Why there was no plan is the verdict's
                    # own start line, the one the slice result carries.
                    from kiln.plate_state import PRINT_AROUND_SENTENCE

                    why = _cli_quiet_start_why(placement_info)
                    if why and str(exc) == PRINT_AROUND_SENTENCE:
                        # The wrap refused for want of a plan, and the start
                        # line says why in full: say it once.  The tier's own
                        # sentence already says what to do; a plan's reason
                        # does not, so the ordinary way follows it.
                        start = ((placement_info or {}).get("placement") or {}).get("start") or {}
                        message = "Kiln won't upload this file." + why + (
                            "" if start.get("tier_required")
                            else " Clear the plate and say so, then slice and print the ordinary way."
                        )
                    else:
                        message = (
                            f"Kiln could not write the file for a start beside what is on the plate ({_plain_words.said(exc)}), so it "
                            "won't upload one. Clear the plate and say so, then slice and print the ordinary way."
                            + why
                        )
                    click.echo(format_error(message, code="QUIET_START_WRAP_FAILED", json_mode=json_mode))
                    sys.exit(1)
                logger.warning("Bambu 3MF wrapping failed: %s", exc)
                if not json_mode:
                    click.echo(f"Warning: Bambu 3MF wrapping failed ({_plain_words.said(exc)}), uploading raw gcode")

        # A plate that still holds the last print is never started onto:
        # the file's own start sequence crosses the plate.  Refused before
        # the upload; the slice on disk is kept.  A file wrapped with the
        # quiet-start plan for this plate passes to the gate.
        _cli_start_refusal(adapter, json_mode, file_name=os.path.basename(upload_path), local_path=upload_path)
        _cli_slots_refusal(
            adapter, json_mode, upload_path, use_ams=use_ams, ams_mapping=parsed_ams_mapping, material=material,
        )

        if not json_mode:
            click.echo(f"Uploading {upload_path}...")

        upload_result = adapter.upload_file(upload_path)
        if not upload_result.success:
            click.echo(
                format_error(
                    upload_result.message or "Upload failed",
                    code="UPLOAD_FAILED",
                    json_mode=json_mode,
                )
            )
            sys.exit(1)

        file_name = upload_result.file_name or os.path.basename(upload_path)

        # Build print kwargs (AMS mapping, etc.)
        print_kwargs: dict[str, Any] = {}
        if upload_path.lower().endswith(".3mf") and os.path.isfile(upload_path):
            # The local copy, so the pre-print gate reads the file's own
            # contract before the printer is told to start.
            print_kwargs["local_file_path"] = os.path.abspath(upload_path)
        if isinstance(adapter, BambuAdapter):
            if parsed_ams_mapping:
                print_kwargs["ams_mapping"] = parsed_ams_mapping
                print_kwargs["use_ams"] = True
            elif use_ams is not None:
                print_kwargs["use_ams"] = use_ams
            from kiln.printers.print_gate import answer_one_color

            answer_one_color(use_ams)

        from kiln.printer_added import terminal_asks

        with terminal_asks():
            print_result = adapter.start_print(file_name, **print_kwargs)
        monitor = _unwatched_start(ctx, print_result)

        if json_mode:
            import json as _json

            click.echo(
                _json.dumps(
                    {
                        "status": "success",
                        "data": {
                            "slice": result.to_dict(),
                            "upload": upload_result.to_dict(),
                            "print": {
                                **_with_window(print_result.to_dict(), window),
                                **({"monitor": monitor} if monitor else {}),
                            },
                            # How many copies went on the plate, beside the
                            # print, as the slice-only output says it.
                            **(
                                {"copies": placement_info["fill"]}
                                if isinstance(placement_info, dict) and isinstance(placement_info.get("fill"), dict)
                                else {}
                            ),
                        },
                    },
                    indent=2,
                )
            )
        else:
            click.echo(format_action("start", print_result.to_dict(), json_mode=False))
            if spool := getattr(print_result, "spool_said", None):
                click.echo(spool)
            if monitor:
                _say_unwatched(monitor)
        if getattr(print_result, "success", False):
            from kiln.cli.printer_added_terminal import say_before_print

            say_before_print(adapter, ask=not json_mode)

    except SlicerNotFoundError as exc:
        click.echo(format_error(str(exc), code="SLICER_NOT_FOUND", json_mode=json_mode))
        sys.exit(1)
    except SlicerError as exc:
        click.echo(format_error(_said_at_the_terminal(exc), code=getattr(exc, "code", "SLICER_ERROR"), json_mode=json_mode))
        sys.exit(1)
    except click.ClickException:
        raise
    except PrinterError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


@cli.command("slicer")
@click.argument("name", nargs=-1)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def slicer_cmd(name: tuple[str, ...], json_mode: bool) -> None:
    """See which slicer Kiln uses, or set your default.

    With no NAME, says which slicer Kiln slices with and why, and lists every
    slicer on this computer.  With one, Kiln slices with it from then on
    unless you name another, and "none" goes back to Kiln picking.  For a
    slicer kept where Kiln doesn't look, give the path of its program.

    \b
    Examples:
        kiln slicer
        kiln slicer "Bambu Studio"
        kiln slicer ~/apps/orca-slicer
        kiln slicer none

    To use one for a single slice: kiln slice part.stl --slicer OrcaSlicer
    """
    from kiln import slicer_choice
    from kiln.slicer import INPUT_EXTENSIONS, SlicerNotFoundError

    asked = " ".join(name).strip()
    if os.path.splitext(asked)[1].lower() in INPUT_EXTENSIONS:
        raise click.UsageError(f"{asked} is a model. To slice it, run: kiln slice {shlex.quote(asked)}")
    if asked:
        try:
            said = slicer_choice.set_default(slicer_choice.typed(asked))["said"]
        except (SlicerNotFoundError, ValueError) as exc:
            code = "SLICER_NOT_FOUND" if isinstance(exc, SlicerNotFoundError) else "NOT_SAVED"
            click.echo(format_error(str(exc), code=code, json_mode=json_mode))
            sys.exit(1)
        now = {**slicer_choice.state(), "message": said}
        click.echo(format_response("success", data=now, json_mode=True) if json_mode else said)
        return
    now = slicer_choice.state()
    here = now["installed"]
    if json_mode:
        error = None if now["path"] else {"code": "SLICER_NOT_FOUND", "message": now["message"]}
        data = now if error is None else {"default": now["default"], "installed": here}
        click.echo(format_response("error" if error else "success", data=data, error=error, json_mode=True))
    else:
        click.echo(now["message"])
        if here:
            rows = [(f"{one['name']} {one['version']}".rstrip(), one["path"]) for one in here]
            width = max(len(label) for label, _path in rows)
            click.echo("\nOn this computer:")
            for label, path in rows:
                click.echo(f"  {label.ljust(width)}  {path}")
            click.echo("\nTo set your default:  kiln slicer NAME   (none goes back to Kiln picking)")
            click.echo("For one slice:        kiln slice FILE --slicer NAME")
        else:
            click.echo("\nOne kept somewhere else?  kiln slicer PATH   (the path of its program)")
    if not now["path"]:
        sys.exit(1)


# ---------------------------------------------------------------------------
# snapshot
# ---------------------------------------------------------------------------


def _fetch_external_snapshot(source: str) -> bytes | None:
    """Fetch a snapshot from an external camera source.

    Supports HTTP/HTTPS URLs and shell commands prefixed with ``cmd:``.
    """
    import subprocess

    if source.startswith(("http://", "https://")):
        import urllib.request

        try:
            with urllib.request.urlopen(source, timeout=10) as resp:
                return resp.read()
        except Exception as exc:
            logger.warning("External snapshot fetch failed: %s", exc)
            return None
    elif source.startswith("cmd:"):
        cmd = source[4:].strip()
        if not cmd:
            return None
        try:
            result = run_program.run(
                cmd,
                shell=True,
                capture_output=True,
                timeout=30,
            )
            if result.returncode == 0 and result.stdout:
                return result.stdout
            logger.warning("External snapshot command failed (exit %d)", result.returncode)
            return None
        except subprocess.TimeoutExpired:
            logger.warning("External snapshot command timed out")
            return None
        except OSError as exc:
            logger.warning("External snapshot command error: %s", exc)
            return None
    else:
        logger.warning("Unknown snapshot source format: %s", source)
        return None


#: What a terminal says after a camera refusal that waits on the camera add-on.
_CAMERA_ADDON_COMMAND = "Add it with: {command}"


def _camera_addon_steps(block: dict[str, Any]) -> list[str]:
    """The line that adds the camera add-on, when *block* waits on the person to add it; its sentence says any other step."""
    return [_CAMERA_ADDON_COMMAND.format(command=block["command"])] if block["status"] == "needed" else []


def _camera_seen_through() -> Any:
    """For a command that shows a picture: a camera Kiln is getting ready is waited for, and said, before the command ends."""
    from kiln import camera_addon

    return camera_addon.seen_through(lambda line: click.echo(line, err=True))


def _camera_addon_block(exc: BaseException) -> dict[str, Any] | None:
    """The camera add-on block when *exc* is a camera refusal waiting on it, else ``None``."""
    from kiln import camera_addon

    return camera_addon.refusal_fields(exc).get(camera_addon.RESULT_KEY)


def _camera_addon_refusal(exc: BaseException, *, json_mode: bool) -> str | None:
    """*exc* said with the command that adds the camera add-on, or ``None`` for any other error.

    JSON carries the refusal's code and the add-on block an agent reads.
    """
    block = _camera_addon_block(exc)
    if block is None:
        return None
    if json_mode:
        from kiln.camera_addon import RESULT_KEY

        return format_response(
            "error",
            data={RESULT_KEY: block},
            error={"code": getattr(exc, "code", None), "message": str(exc)},
            json_mode=True,
        )
    return "\n".join([click.style(str(exc), fg="yellow"), *_camera_addon_steps(block)])


@cli.command()
@click.option("--output", "-o", default=None, type=click.Path(), help="Save snapshot to file.")
@click.option(
    "--source",
    "-s",
    default=None,
    help="External camera source: URL (http://...) or shell command (cmd:ffmpeg ...).",
)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON (base64 encoded).")
@click.pass_context
def snapshot(ctx: click.Context, output: str | None, source: str | None, json_mode: bool) -> None:
    """Capture a webcam snapshot from the printer.

    Saves the image to a file (--output) or prints base64-encoded data
    in JSON mode.  Supports OctoPrint, Moonraker, and Creality webcams when exposed by the backend.
    """
    import base64

    try:
        if source is None:
            source = os.environ.get("KILN_CAMERA_SOURCE", "").strip() or None

        if source:
            from kiln.printers.base import require_picture

            image_data = require_picture(
                _fetch_external_snapshot(source),
                who="Your camera source",
                hint="Check that it gives the camera's snapshot image, not a web page.",
            )
        else:
            adapter = _get_adapter_from_ctx(ctx)
            with _camera_seen_through():
                image_data = adapter.get_snapshot()

        if image_data is None:
            click.echo(
                format_error(
                    "Webcam not available or not supported by this printer.",
                    code="NO_WEBCAM",
                    json_mode=json_mode,
                )
            )
            sys.exit(1)

        if output:
            _safe = os.path.realpath(output)
            _home = os.path.expanduser("~")
            _tmpdir = os.path.realpath(tempfile.gettempdir())
            _allowed_prefixes = (_home, _tmpdir)
            if not any(_safe.startswith(p) for p in _allowed_prefixes):
                click.echo(
                    format_error(
                        "Output path must be under home directory or a temp directory.",
                        code="VALIDATION_ERROR",
                        json_mode=json_mode,
                    )
                )
                sys.exit(1)
            os.makedirs(os.path.dirname(_safe) or ".", exist_ok=True)
            with open(_safe, "wb") as f:
                f.write(image_data)
            data = {
                "file": output,
                "size_bytes": len(image_data),
            }
            click.echo(format_response("success", data=data, json_mode=json_mode))
        elif json_mode:
            import json as _json

            click.echo(
                _json.dumps(
                    {
                        "status": "success",
                        "data": {
                            "image_base64": base64.b64encode(image_data).decode("ascii"),
                            "size_bytes": len(image_data),
                        },
                    },
                    indent=2,
                )
            )
        else:
            default_path = os.path.join(os.path.expanduser("~"), ".kiln", "snapshots", "kiln_snapshot.jpg")
            os.makedirs(os.path.dirname(default_path), exist_ok=True)
            with open(default_path, "wb") as f:
                f.write(image_data)
            click.echo(f"Snapshot saved to {default_path} ({len(image_data)} bytes)")

    except click.ClickException:
        raise
    except PrinterError as exc:
        click.echo(_camera_addon_refusal(exc, json_mode=json_mode) or format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


# ---------------------------------------------------------------------------
# wait
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--interval", "-i", default=5.0, help="Poll interval in seconds (default 5).")
@click.option(
    "--timeout", "-t", "max_timeout", default=0, type=float, help="Maximum wait time in seconds (0 = unlimited)."
)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON on completion.")
@click.pass_context
def wait(ctx: click.Context, interval: float, max_timeout: float, json_mode: bool) -> None:
    """Block until the current print finishes.

    Polls printer status at the given interval.  Exits with code 0 when the
    printer says the print finished (or nothing was printing), 1 on
    failure/cancellation/error, 3 when the print has stopped at a planned
    hardware stop and waits for a person, and 4 when Kiln can't tell how the
    print ended: the printer went idle without saying, or stopped answering.
    A printer that stops answering is waited for: its print may still be going.
    A print carrying a hardware plan also says when a stop is close.
    """
    import time as _time

    from kiln.hardware_stops import observe as _observe_hardware
    from kiln.print_figures import REPLY_KEY, duration, report_of
    from kiln.printers.base import (
        NO_WORD_STATES,
        NothingBehind,
        PrinterStatus,
        silence_in_words,
        status_is_unreachable,
        why_it_stopped,
    )
    from kiln.printers.job_identity import SeenAs
    from kiln.printers.progress_motion import stall_threshold_seconds

    try:
        adapter = _get_adapter_from_ctx(ctx)
        start = _time.time()
        saw_a_print = False
        heard_at: float | None = None
        gone, waiting_for = NothingBehind(), SeenAs()

        while True:
            state = job = None
            try:
                state = adapter.get_state()
                if not status_is_unreachable(state.effective_state):
                    job = adapter.get_job()
            except PrinterError:
                if heard_at is None:
                    raise
            if job is None:
                if heard_at is None:
                    from kiln.cli.config import configured_printer_name

                    name = configured_printer_name(ctx.obj.get("printer")) or "The printer"
                    raise _printer_did_not_answer(adapter, state, "wait for the print", name)
                silent_for = _time.time() - heard_at
                out_of_time = max_timeout > 0 and _time.time() - start >= max_timeout
                if gone.for_too_long(state) or silent_for >= stall_threshold_seconds() or out_of_time:
                    message = gone.print_stopped if gone.since is not None else (
                        f"Kiln hasn't been able to reach the printer for {silence_in_words(silent_for)}, so it doesn't "
                        "know how the print is going. The print may still be running."
                    )
                    data = {"ended_as": "unknown", "message": message, "elapsed_seconds": round(_time.time() - start, 1)}
                    click.echo(format_response("unknown", data=data, json_mode=json_mode))
                    sys.exit(4)
                _time.sleep(interval)
                continue
            unseen_for = 0.0 if heard_at is None else _time.time() - heard_at
            if waiting_for.another_print(state, job, unseen_for=unseen_for):
                now_on = fence(job.file_name) if job.file_name else "another print"
                message = (
                    f"The printer has {now_on} on it now, so the print Kiln was waiting for has ended. Kiln didn't "
                    "see how it came out."
                )
                data = {"ended_as": "unknown", "message": message, "elapsed_seconds": round(_time.time() - start, 1)}
                click.echo(format_response("unknown", data=data, json_mode=json_mode))
                sys.exit(4)
            heard_at, gone.since = _time.time(), None
            if state.confirmed_state not in NO_WORD_STATES | {PrinterStatus.IDLE}:
                saw_a_print = True

            hardware = _observe_hardware(adapter, state, job, announce="chat")
            if hardware and hardware["stage"] == "now":
                if json_mode:
                    click.echo(format_response("success", data={"final_state": "paused", "hardware": hardware},
                                               json_mode=True))
                else:
                    click.echo("\n" + "\n".join(_hardware_lines(hardware)))
                sys.exit(3)
            if (
                hardware
                and hardware["new"]
                and hardware["stage"] in ("coming_up", "missed", "passed_unseen")
                and not json_mode
            ):
                click.echo("\n" + "\n".join(_hardware_lines(hardware)))

            # Terminal states
            if state.confirmed_state == PrinterStatus.IDLE:
                from kiln.printers.base import ENDING_UNKNOWN, ending_on_evidence

                # How it ended, on evidence only: an idle printer that names no
                # ending is not a finished print.
                ended_as = ending_on_evidence(state, job)
                data = {
                    "final_state": state.state.value,
                    "ended_as": ended_as,
                    "file_name": job.file_name,
                    "elapsed_seconds": round(_time.time() - start, 1),
                }
                if hardware and hardware["stage"] == "after_print":
                    data["hardware"] = hardware
                if not saw_a_print:
                    # Idle at the first look: there was no print to wait for.
                    data["ended_as"] = None
                    data["message"] = "Nothing was printing, so there was nothing to wait for."
                    click.echo(format_response("success", data=data, json_mode=json_mode))
                    return
                # What the print took: ``elapsed_seconds`` is only this wait's.
                figures = report_of(adapter, state, job)
                if json_mode:
                    data[REPLY_KEY] = figures.to_dict()
                else:
                    data["waited"] = duration(data.pop("elapsed_seconds"))
                    click.echo("\n" + "\n".join(figures.lines))
                if ended_as == ENDING_UNKNOWN:
                    data["message"] = (
                        "The printer is idle and didn't say how the print ended, "
                        "so Kiln can't tell whether it finished."
                    )
                    click.echo(format_response("unknown", data=data, json_mode=json_mode))
                    sys.exit(4)
                if ended_as in ("failed", "cancelled"):
                    said = "failed" if ended_as == "failed" else "was cancelled"
                    click.echo(format_response(
                        "error", data=data, error={"message": f"The printer says the print {said}."},
                        json_mode=json_mode,
                    ))
                    sys.exit(1)
                click.echo(format_response("success", data=data, json_mode=json_mode))
                if hardware and hardware["stage"] == "after_print" and not json_mode:
                    click.echo("\n".join(_hardware_lines(hardware)))
                return

            # ``effective_state``: a fault takes the headline while the machine goes
            # on doing what it was doing, and this asks what it is doing.
            if state.effective_state is PrinterStatus.ERROR:
                figures = report_of(adapter, state, job)
                why = why_it_stopped(state)
                data = {
                    "final_state": state.state.value,
                    "file_name": job.file_name,
                    "elapsed_seconds": round(_time.time() - start, 1),
                    REPLY_KEY: figures.to_dict(),
                }
                if json_mode:
                    click.echo(
                        format_response(
                            "error",
                            data=data,
                            error={"code": "PRINT_FAILED", "message": why},
                            json_mode=True,
                        )
                    )
                else:
                    click.echo(for_a_person(f"The print failed. {why}"))
                    click.echo("\n".join(figures.lines))
                sys.exit(1)

            # Still printing/paused — show progress
            if not json_mode and job.completion is not None:
                from kiln.cli.output import progress_bar

                click.echo(f"\r  {progress_bar(job.completion)}  ", nl=False)

            # Timeout check
            if max_timeout > 0 and (_time.time() - start) >= max_timeout:
                click.echo(
                    format_error(
                        f"Timed out after {max_timeout}s",
                        code="TIMEOUT",
                        json_mode=json_mode,
                    )
                )
                sys.exit(1)

            _time.sleep(interval)

    except KeyboardInterrupt:
        if not json_mode:
            click.echo("\nInterrupted.")
        sys.exit(130)
    except click.ClickException:
        raise
    except PrinterError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


# ---------------------------------------------------------------------------
# monitor
# ---------------------------------------------------------------------------


_SEVERITY_COLOR = {
    "clear": "green",
    "amber": "yellow",
    "red": "red",
    "critical": "red",
    "warning": "yellow",
    "ok": "green",
}


def _render_smart_monitoring_panel(health_monitor, printer_name: str) -> None:
    """Render the Smart Monitoring lines under the status row.

    Mirrors the fields from MCP ``monitor_print``: monitoring summary,
    predictive risk, predictive red issue, detective failure match, and
    auto-pause status.
    Each line only appears when its underlying state is present.

    Best-effort: any helper failure debug-logs and skips the affected
    line; the panel itself only renders when monitoring is active.
    """
    signals = health_monitor.get_latest_signals(printer_name)
    if not signals.get("monitoring_active"):
        return

    # Render — Rich when available, plain text fallback otherwise.
    try:
        from rich.console import Console
        from rich.panel import Panel
        from rich.text import Text
        rich_available = True
    except ImportError:
        rich_available = False

    sid = signals.get("session_id") or ""
    sid_short = sid[:8] if sid else "?"
    body_lines: list[tuple[str, str]] = []
    body_lines.append((
        "default",
        f"Monitoring: {signals.get('report_count', 0)} reports, "
        f"{signals.get('issue_count', 0)} issues, session {sid_short}",
    ))

    risk = signals.get("risk")
    if risk:
        kinds = risk.get("kinds") or []
        kinds_str = ", ".join(kinds) if kinds else "(no signals)"
        severity = (risk.get("severity") or "clear").lower()
        body_lines.append((
            _SEVERITY_COLOR.get(severity, "default"),
            f"Risk: {severity} ({kinds_str})",
        ))

    pred = signals.get("predictive")
    if pred:
        severity = (pred.get("severity") or "red").lower()
        body_lines.append((
            _SEVERITY_COLOR.get(severity, "red"),
            f"Predictive: {severity} {pred.get('kind', 'signal')} — "
            f"{pred.get('detail', '') or '(no detail)'}",
        ))

    det = signals.get("detective")
    if det:
        det_age = ""
        reported_at = det.get("reported_at")
        if reported_at:
            try:
                age_s = max(0.0, time.time() - float(reported_at))
                det_age = (
                    f", {age_s / 60.0:.0f}m ago"
                    if age_s >= 60
                    else f", {age_s:.0f}s ago"
                )
            except (TypeError, ValueError):
                pass
        severity = (det.get("severity") or "warning").lower()
        body_lines.append((
            _SEVERITY_COLOR.get(severity, "yellow"),
            f"Detective: {severity} {det.get('failure_type', 'failure')} "
            f"({(det.get('failure_id') or 'n/a')[:8]}{det_age})",
        ))

    ap = signals.get("auto_pause")
    if ap:
        ap_age_s = float(ap.get("age_seconds") or 0.0)
        ap_age = (
            f"{ap_age_s / 60.0:.0f}m ago"
            if ap_age_s >= 60
            else f"{ap_age_s:.0f}s ago"
        )
        from kiln.print_health_monitor import auto_pause_in_words

        body_lines.append((
            "yellow",
            f"Auto-pause: {ap_age} "
            f"({ap.get('issue_type', 'issue')} -> {auto_pause_in_words(ap)})",
        ))

    if rich_available:
        text = Text()
        for idx, (style, line) in enumerate(body_lines):
            text.append(line, style=style if style != "default" else None)
            if idx < len(body_lines) - 1:
                text.append("\n")
        Console().print(
            Panel(text, title="Smart Monitoring", border_style="blue", padding=(0, 1)),
        )
    else:
        click.echo("    [Smart Monitoring]")
        for _, line in body_lines:
            click.echo(f"    {line}")


#: How long ``kiln monitor`` waits for a print to start on a printer that isn't printing.
_PRINT_START_WAIT_S = 300.0

#: What ``kiln monitor`` says of each way a print ends, and its exit code: the same codes as ``kiln wait``.
_PRINT_ENDED: dict[str, tuple[str, int]] = {
    "completed": ("The printer says the print finished.", 0),
    "failed": ("The printer says the print failed.", 1),
    "cancelled": ("The printer says the print was canceled.", 1),
    "unknown": (
        "The printer is idle and didn't say how the print ended, so Kiln can't tell whether it finished.",
        4,
    ),
}


def _printer_did_not_answer(adapter: Any, state: Any, doing: str, printer_name: str) -> PrinterError:
    """The refusal for a printer whose reading says Kiln can't talk to it: why, and the step that fixes it."""
    from kiln import printer_reach
    from kiln.printers.base import PrinterStatus, diagnose_read_failure
    from kiln.server import _unreachable_evidence

    reading = state.effective_state
    cause, remedy = state.cause, state.remedy
    if not (cause and remedy):
        found = diagnose_read_failure(reading.value, **_unreachable_evidence(printer_name))
        cause, remedy = cause or found.cause, remedy or found.remedy
    code = printer_reach.REFUSED_ACCESS if reading is PrinterStatus.UNAUTHORIZED else printer_reach.DID_NOT_ANSWER
    said = printer_reach.reply(
        PrinterError(reading.value), printer_reach.Miss(code, cause, remedy),
        doing=doing, printer=printer_name, backend=getattr(adapter, "name", None),
    )
    return PrinterError(said["error"]["message"], code=code)


def _how_the_print_ended(state: Any, job: Any) -> str | None:
    """How the print a watch was on has ended, or ``None`` while nothing says it has."""
    from kiln.printers.base import PrinterStatus, ending_on_evidence

    if state.confirmed_state is PrinterStatus.IDLE:
        return ending_on_evidence(state, job)
    return "failed" if state.confirmed_state is PrinterStatus.ERROR else None


def _reports_until_it_stops(health_monitor: Any, session_id: str, deadline: float | None) -> Iterator[Any]:
    """Every report of a watch, however far apart they come, until the watch stops or *deadline* passes.

    Asked for a second at a time, so Ctrl+C is answered on every system.
    """
    while deadline is None or time.monotonic() < deadline:
        try:
            yield from health_monitor.iter_reports(session_id, timeout=1.0)
        except KeyError:  # the watch has stopped
            return
        if not health_monitor.get_session(session_id).is_watching:
            return


@cli.command()
@click.option("--interval", default=10.0, type=float, help="State poll interval in seconds (default: 10).")
@click.option("--auto-pause/--no-auto-pause", default=True, help="Auto-pause on critical alerts (default: enabled).")
@click.option("--auto-cancel", is_flag=True, default=False, help="Auto-cancel on emergency alerts (default: disabled).")
@click.option("--timeout", default=0.0, type=float, help="Max monitoring time in seconds (0 = unlimited).")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON Lines to stdout.")
@click.pass_context
def monitor(ctx: click.Context, interval: float,
            auto_pause: bool, auto_cancel: bool, timeout: float, json_mode: bool) -> None:
    """Monitor a print job for safety anomalies.

    Runs for the duration of the print, polling printer state at --interval,
    and says how the print ended.  With nothing printing yet, waits up to
    five minutes for a print to start.  Detects temperature drift, stalls,
    errors, and connection loss using the same predictive + detective stack
    the MCP tools use.  Auto-pauses on critical alerts by default; losing
    touch with the printer never pauses it.

    Surfaces the same Tier-1 smart-monitoring fields the MCP
    ``monitor_print`` tool reports — predictive risk, detective failure
    matches, auto-pause status, auto-recover stage, and reroute hints —
    in both the Rich terminal panel and the JSON Lines stream.

    \b
    Exit codes:
      0  — print completed successfully
      1  — print failed or was canceled, no print started, --timeout ran
           out first, or monitoring error
      4  — the printer went idle without saying how the print ended
      130 — interrupted by Ctrl+C

    \b
    Examples:
      kiln monitor                        # Rich terminal output, auto-pause on
      kiln monitor --json                 # JSON Lines for agent consumption
      kiln monitor --interval 5           # Poll every 5 seconds
      kiln monitor --auto-cancel          # Also auto-cancel on emergency

    \b
    Note: --snapshot-interval and --snapshot-dir were removed in this
    release; the periodic snapshot-to-disk loop is not currently wired
    (use --json output for snapshot paths instead).  If you need
    snapshot-to-disk back, file an issue and the loop can be ported as
    a real feature rather than a soft no-op flag.
    """
    import time as _time

    from kiln.print_health_monitor import (
        OFF_HEATER_STATES,
        HealthSeverity,
        MonitorPolicy,
        PrintHealthMonitor,
    )
    from kiln.printers.base import UNREACHABLE_STATES, NothingBehind, PrinterStatus, silence_in_words, why_it_stopped
    from kiln.printers.engagement import current as engaged_with
    from kiln.printers.engagement import internal_read

    deadline = _time.monotonic() + timeout if timeout > 0 else None

    def say(message: str, **facts: Any) -> None:
        """The watch's own word, beside its reports: a sentence, or one JSON object with --json."""
        if json_mode:
            click.echo(json.dumps({"ts": _time.time(), "printer": printer_name, **facts, "message": message}))
        else:
            click.echo(for_a_person(f"  {message}"))

    try:
        # The health monitor looks the printer up in the registry by name on
        # every tick, so this command puts it there, under its saved name.
        from kiln.cli.config import configured_printer_name
        from kiln.registry import get_printer_registry

        asked_for = ctx.obj.get("printer")
        adapter = _get_adapter_from_ctx(ctx)
        printer_name = configured_printer_name(asked_for) or asked_for or "default"
        if printer_name not in get_printer_registry():
            get_printer_registry().register(printer_name, adapter)
        # The printer Kiln is already working with, so a plan for one printer is
        # held to one here too, however many terminals are open.
        if (working_with := engaged_with()) is not None:
            _reach_saved_printers({working_with.label: working_with.label})

        state = adapter.get_state()
        if state.effective_state in UNREACHABLE_STATES:
            raise _printer_did_not_answer(adapter, state, "watch the print", printer_name)
        if not state.is_occupied:
            say(
                f"Nothing is printing on '{printer_name}' yet. Kiln starts watching when a print does.",
                waiting_for_a_print=True,
            )
            give_up = _time.monotonic() + _PRINT_START_WAIT_S
            give_up = give_up if deadline is None else min(give_up, deadline)
            began = _time.monotonic()
            while not state.is_occupied:
                if _time.monotonic() >= give_up:
                    say(
                        f"No print started on '{printer_name}' in {silence_in_words(_time.monotonic() - began)}, "
                        "so Kiln stopped watching. Start a print, then run this again.",
                        ended_as=None,
                    )
                    sys.exit(1)
                _time.sleep(min(max(interval, 0.1), 2.0))
                state = adapter.get_state()

        # Build the policy directly from the CLI flags.  Wall-clock
        # timeout becomes the session timeout; check_count is set high
        # so a long print isn't capped by the default 5-tick limit; the
        # user-facing --timeout flag is the authoritative wall-clock cap.
        policy = MonitorPolicy(
            check_delay_seconds=0,       # CLI mode: start checking immediately
            check_count=10**9,           # effectively unlimited; --timeout caps
            check_interval_seconds=int(max(1.0, interval)),
            auto_pause_on_failure=auto_pause,
            auto_cancel_on_emergency=auto_cancel,
            session_timeout_seconds=float(timeout) if timeout > 0 else 0.0,
        )

        if not json_mode:
            click.echo(f"  Monitoring printer '{printer_name}' (poll every {interval}s, "
                       f"Ctrl+C to stop)")
            # What is watching this print — the printer's own detectors and
            # Kiln's, from kiln-pro when it is installed — said before the
            # session starts, so nobody walks away on a watch that is not
            # there.  Absent without kiln-pro, like the camera line.
            from kiln.server import _coverage_line_for

            _coverage = _coverage_line_for(printer_name)
            if _coverage:
                click.echo(f"  {_coverage}")
            flags = []
            if auto_pause:
                flags.append("auto-pause")
            if auto_cancel:
                flags.append("auto-cancel")
            if flags:
                click.echo(f"  Safety: {', '.join(flags)}")
            click.echo()

        health_monitor = PrintHealthMonitor()
        session_id = health_monitor.start_monitoring(
            printer_name,
            interval_seconds=float(interval),
            policy=policy,
            output_stream=sys.stdout if json_mode else None,
            enable_report_queue=True,
        )

        # In JSON mode the monitor itself writes the NDJSON stream; in Rich
        # mode each report is rendered here.  In both, each report is
        # followed by a look at whether the print is over.
        from kiln.cli.output import progress_bar

        ended_as: str | None = None
        gone = NothingBehind()
        try:
            for report in _reports_until_it_stops(health_monitor, session_id, deadline):
                job: Any = None
                try:
                    with internal_read():
                        state = adapter.get_state()
                        if gone.for_too_long(state):
                            break
                        job = adapter.get_job()
                        ended_as = _how_the_print_ended(state, job)
                except PrinterError as exc:  # not answering: the report says so, and the watch goes on
                    logger.debug("no reading of the print from %s: %s", printer_name, exc)

                if not json_mode:
                    metrics = {m.metric_name: m for m in report.metrics}

                    parts: list[str] = []
                    for heater_label, metric_name in (("Hotend", "hotend_temperature"), ("Bed", "bed_temperature")):
                        heater = metrics.get(metric_name)
                        if heater is not None:
                            setting = "(off)" if heater.heater_state in OFF_HEATER_STATES else f"→ {heater.expected_value:.0f}°C"
                            if heater.tool is not None:
                                heater_label = f"{heater_label} T{heater.tool}"
                            parts.append(f"{heater_label}: {heater.current_value:.1f}°C {setting}")

                    progress = metrics.get("print_progress")
                    if progress is not None:
                        parts.append(progress_bar(progress.current_value))

                    parts.append(f"phase={report.phase.value}")
                    parts.append(f"status={report.overall_status.value}")

                    click.echo("  " + "  ".join(parts))

                    # Surface any critical metric details right after
                    # the status line so the operator sees what tripped.
                    for m in report.metrics:
                        if m.severity == HealthSeverity.CRITICAL and m.detail:
                            click.echo(f"    [CRITICAL] {m.detail}")
                        elif m.severity == HealthSeverity.WARNING and m.detail:
                            click.echo(f"    [WARNING]  {m.detail}")

                    # A print carrying a hardware plan: each moment once, as it comes.
                    try:
                        from kiln.hardware_stops import observe as _observe_hardware

                        _hw = _observe_hardware(adapter, state, job, announce="chat") if job is not None else None
                    except Exception as _hw_exc:  # noqa: BLE001 -- never break a monitor tick
                        logger.debug("hardware plan read skipped: %s", _hw_exc)
                        _hw = None
                    if _hw and _hw["new"]:
                        click.echo("\n".join(_hardware_lines(_hw)))

                    # Smart-monitoring panel — surfaces the same Tier-1
                    # fields the MCP monitor_print one-shot reports.
                    # Skipped when monitoring is inactive so a healthy
                    # tick keeps the existing compact output.  Best-
                    # effort: any rendering failure debug-logs and the
                    # tick continues without the panel.
                    try:
                        _render_smart_monitoring_panel(
                            health_monitor, printer_name,
                        )
                    except Exception as _smart_exc:
                        logger.debug(
                            "Smart-monitoring panel render skipped: %s",
                            _smart_exc,
                        )

                if ended_as is not None:
                    break
        finally:
            # Always tear down the background monitor so the daemon
            # thread stops.  KeyError if it already exited cleanly.
            with contextlib.suppress(KeyError):
                health_monitor.stop_monitoring(printer_name)

        if ended_as is None and gone.since is not None:
            say(gone.print_stopped, session_id=session_id, ended_as="unknown")
            sys.exit(4)
        if ended_as is None:
            when = f"after {silence_in_words(timeout)}, the time set with --timeout" if timeout > 0 else "early"
            say(
                f"Kiln stopped watching {when}. As far as Kiln can tell, the print is not over.",
                session_id=session_id, ended_as=None,
            )
            sys.exit(1)
        said, exit_code = _PRINT_ENDED[ended_as]
        if state.confirmed_state is PrinterStatus.ERROR:
            said = f"{said} {why_it_stopped(state)}"
        say(said, session_id=session_id, ended_as=ended_as)
        sys.exit(exit_code)

    except KeyboardInterrupt:
        if not json_mode:
            click.echo("\nMonitoring interrupted.")
        sys.exit(130)
    except click.ClickException:
        raise
    except PrinterError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


# ---------------------------------------------------------------------------
# history
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--limit", "-n", default=20, help="Number of records (default 20).")
@click.option(
    "--status",
    "-s",
    "filter_status",
    default=None,
    type=click.Choice(["completed", "failed", "cancelled", "unknown"]),
    help="Filter by how the print ended.",
)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def history(limit: int, filter_status: str | None, json_mode: bool) -> None:
    """Show print history from the local database, newest first.

    Every print this computer saw end, started from the queue or directly,
    with how it ended, how long it took and, for a print Kiln started, the
    plastic and color it was made in and how much it used, where known.
    """
    try:
        from kiln.persistence import get_db

        db = get_db()
        prints = db.list_print_history(status=filter_status, limit=min(limit, 100))
        from kiln.material_used import for_prints, with_material_used

        used = for_prints(prints)
        jobs = [
            {**with_material_used(p, used.get(p.get("job_id"))), "id": p.get("job_id"),
             "submitted_at": p.get("started_at") or p.get("completed_at") or p.get("created_at")}
            for p in prints
        ]

        click.echo(format_history(jobs, json_mode=json_mode))

    except OSError as exc:
        click.echo(
            format_error(
                f"Failed to read print history: {_plain_words.said(exc)}. Check database at ~/.kiln/kiln.db",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to read print history: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


# ---------------------------------------------------------------------------
# order (fulfillment services)
# ---------------------------------------------------------------------------


@cli.group()
def order() -> None:
    """Outsource prints to external manufacturing services.

    Use subcommands to get quotes, place orders, and track shipments
    through configured fulfillment providers.
    """


def _order_service_or_served() -> Any:
    """The order service for an ordering command: the one kiln-pro installs
    (:mod:`kiln.fulfillment_service`), else the one that orders through
    Kiln's servers (:mod:`kiln._pro_order_bridge`), which every plain
    install runs with.  A miss there is raised as the service's own error
    type, worded with its cause; :func:`format_error` answers with it."""
    from kiln.fulfillment_service import order_service

    service = order_service()
    if service is None:
        from kiln._pro_order_bridge import served_service

        return served_service()
    return service


def _require_order_service(json_mode: bool) -> Any:
    """The order service for an ordering command (:func:`_order_service_or_served`).

    *json_mode* is kept for the commands that pass it; no refusal is said
    here any more, because an install without the order service orders
    through Kiln's servers instead of being turned away.
    """
    del json_mode
    return _order_service_or_served()


def _typed_country(typed: str) -> str:
    """A two-letter country code from what a person typed."""
    from kiln.fulfillment_service import ship_to

    code = ship_to(typed)
    if len(code) != 2 or not code.isalpha():
        raise click.UsageError("Type the country's two-letter code, like US or DE.")
    return code


def _country_or_ask(country: str, *, json_mode: bool) -> str:
    """The country a mailed print ships to: the one given, else what the
    person at this terminal answers, else ``""`` when nobody is here to ask
    (``--json``, a script)."""
    from kiln.fulfillment_service import COUNTRY_NEEDED, ship_to

    given = ship_to(country)
    if given or json_mode or not _sharing_confirmable():
        return given
    click.echo(COUNTRY_NEEDED)
    return click.prompt("Two-letter country code, like US or DE", value_proc=_typed_country)


def _country_or_refuse(country: str, *, json_mode: bool) -> str:
    """:func:`_country_or_ask`, for a command that has nothing to say without
    a country: it stops with the question."""
    from kiln.fulfillment_service import COUNTRY_NEEDED, COUNTRY_NEEDED_CODE

    answered = _country_or_ask(country, json_mode=json_mode)
    if not answered:
        click.echo(format_error(COUNTRY_NEEDED, code=COUNTRY_NEEDED_CODE, json_mode=json_mode))
        if not json_mode:
            click.echo("Add it as `--country`, with its two-letter code: `--country DE`.")
        sys.exit(1)
    return answered


def _get_fulfillment_provider(service: Any) -> Any:
    """Create a fulfillment provider from env config.

    Uses the order service's provider registry to select the right provider
    based on ``KILN_FULFILLMENT_PROVIDER`` or auto-detect from API key env vars.
    """
    try:
        return service.get_provider()
    except KeyError as exc:  # the setting itself is missing
        raise click.ClickException(
            "No print service is set up. Set `KILN_FULFILLMENT_PROVIDER` and that service's API key."
        ) from exc
    except (RuntimeError, ValueError) as exc:
        raise click.ClickException(
            f"The print service isn't set up right: {_plain_words.said(exc)}. "
            "Set `KILN_FULFILLMENT_PROVIDER` and that service's API key."
        ) from exc


def _order_routing(
    provider_name: Any, provider_order_id: Any = "", shipping_country: Any = "",
) -> dict[str, Any]:
    """The print service's terms and ownership, as every order reply carries them.

    A provider without a plain-text name has no recorded terms: its reply
    carries none rather than a name that cannot be written out.
    """
    from kiln.server import _provider_routing_metadata

    return _provider_routing_metadata(
        provider_name if isinstance(provider_name, str) else "",
        provider_order_id=provider_order_id if isinstance(provider_order_id, str) else "",
        shipping_country=shipping_country if isinstance(shipping_country, str) else "",
    )


def _order_words(service: Any, message: str, *args: Any) -> list[str]:
    """The lines the order service words for the person, or none.

    The same words every other ordering door says; how an answer is worded
    never costs the person the answer itself.
    """
    word = getattr(service, message, None)
    if word is None:
        return []
    try:
        return [str(line) for line in word(*args)]
    except Exception:
        logger.warning("Could not word the order service's %s", message, exc_info=True)
        return []


def _echo_words(lines: list[str]) -> None:
    """Print worded lines ahead of the details they summarize."""
    if lines:
        click.echo("\n".join(lines))
        click.echo()


def _echo_order_waits(refusal: Any, *, json_mode: bool) -> None:
    """Print an order that waits for the person's own yes: nothing was
    ordered yet, the question, and the page where they say yes, each on a
    line of its own so the link prints whole."""
    from kiln._pro_order_bridge import waiting_lines

    waiting = dict(refusal.waiting)
    if json_mode:
        click.echo(format_response(
            "error",
            error={"code": refusal.code, "message": str(refusal), "placed": False, **waiting},
            json_mode=True,
        ))
        return
    click.echo("\n".join(waiting_lines(waiting)))
    click.echo()
    click.echo(str(refusal))


@order.command("materials")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def order_materials(json_mode: bool) -> None:
    """List available materials from fulfillment services."""
    service = _require_order_service(json_mode)
    try:
        provider = _get_fulfillment_provider(service)
        materials = provider.list_materials()
        click.echo(format_materials([m.to_dict() for m in materials], json_mode=json_mode))
    except click.ClickException:
        raise
    except FulfillmentError as exc:
        click.echo(
            format_error(
                f"Failed to list fulfillment materials: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to list fulfillment materials: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


@order.command("quote")
@click.argument("file_path", type=click.Path(exists=True))
@click.option("--material", "-m", required=True, help="Material ID (from 'kiln order materials').")
@click.option("--quantity", "-q", default=1, help="Number of copies (default 1).")
@click.option("--country", default="", help="Country it ships to, as its two-letter code (US, DE). The price depends on it.")
@click.option("--as-sent", "as_sent", is_flag=True, help="Price the file exactly as it is, without standing it up.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def order_quote(file_path: str, material: str, quantity: int, country: str, as_sent: bool, json_mode: bool) -> None:
    """Get a manufacturing quote for a 3D model.

    Upload a model file (STL, 3MF, OBJ) and receive pricing, lead time,
    and shipping options from Craftcloud's network of 150+ print services.
    The price is for one country: Kiln asks which one when ``--country`` is
    left out, before the file is read, and never assumes it.
    A model that arrived with no real size is refused before it is uploaded;
    set its size with ``rescale_model(file_path, longest_side_mm=...)`` first.
    A model that arrived lying down is priced standing up, from a turned
    copy; the file named is never rewritten (``--as-sent`` prices it as is).
    """
    from kiln.arrival import priced_size, size_not_chosen
    from kiln.fulfillment_service import file_to_price

    country = _country_or_refuse(country, json_mode=json_mode)
    if (refusal := size_not_chosen(file_path)) is not None:
        click.echo(format_error(refusal["message"], code=refusal["code"], json_mode=json_mode))
        sys.exit(1)
    priced = file_to_price(file_path, keep_as_sent=as_sent)
    service = _require_order_service(json_mode)
    try:
        from kiln.billing import BillingLedger
    except ImportError:
        BillingLedger = None

    try:
        provider = _get_fulfillment_provider(service)
        quote = provider.get_quote(
            service.QuoteRequest(
                file_path=priced.path,
                material_id=material,
                file_name=Path(file_path).name,
                quantity=quantity,
                shipping_country=country,
            )
        )
        quote_data = quote.to_dict()
        # Every price says which country it is for.
        quote_data["shipping_country"] = country
        kiln_fee = 0.0
        # Kiln's servers price their fee into the quote they return; only a
        # provider this machine settles with has the fee worked out here.
        from kiln.fulfillment_service import server_takes_fee

        if BillingLedger is not None and not server_takes_fee(provider):
            ledger = BillingLedger()
            fee_calc = ledger.calculate_fee(quote.total_price, currency=quote.currency)
            quote_data["kiln_fee"] = fee_calc.to_dict()
            quote_data["total_with_fee"] = float(fee_calc.total_cost)
            kiln_fee = float(getattr(fee_calc, "fee_amount", 0) + getattr(fee_calc, "tax_amount", 0))
        # The one price sheet every door serves, built by the order service,
        # so the total shown is the delivered total, shipping included.
        sheet = getattr(service, "price_sheet", None)
        if sheet is not None:
            try:
                quote_data["price_sheet"] = sheet(quote, kiln_fee=kiln_fee)
            except Exception:
                logger.warning("Could not build the price sheet for quote %s", quote.quote_id, exc_info=True)
        # The print service's terms ride every quote, as at every other door;
        # a quote is never lost to how its terms are read.
        try:
            routing = _order_routing(provider.name, shipping_country=country)
        except Exception:
            logger.warning("Could not read the print service's terms", exc_info=True)
            routing = {}
        quote_data.update(routing)
        if priced.pose:
            quote_data["pose"] = priced.block()
        said = priced_size(priced.path)
        if said is not None:
            quote_data["priced_size_mm"] = said[0]
        if not json_mode and priced.line():
            click.echo(priced.line())
        click.echo(format_quote(quote_data, json_mode=json_mode))
        if not json_mode and said is not None:
            click.echo(said[1])
        if not json_mode:
            tax = routing.get("provider_tax_note")
            terms = [tax] if tax else []
            terms.extend(routing.get("provider_order_terms") or [])
            if routing.get("provider_terms_url"):
                terms.append(f"The print service's full terms: {routing['provider_terms_url']}")
            if terms:
                click.echo()
                click.echo("\n".join(terms))
    except click.ClickException:
        raise
    except FileNotFoundError as exc:
        click.echo(format_error(str(exc), code="FILE_NOT_FOUND", json_mode=json_mode))
        sys.exit(1)
    except FulfillmentError as exc:
        click.echo(
            format_error(
                f"Quote request failed: {_plain_words.said(exc)}. Verify the material ID with 'kiln order materials'.",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Quote request failed: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


def _build_fulfillment_shipping_address(
    *,
    first_name: str,
    last_name: str,
    email: str,
    phone: str,
    street: str,
    street2: str,
    city: str,
    state: str,
    postal_code: str,
    country: str,
    company: str,
    vat_id: str,
) -> dict[str, str]:
    """Build a provider shipping address from CLI options."""
    provided = {
        "first_name": first_name.strip(),
        "last_name": last_name.strip(),
        "email": email.strip(),
        "phone": phone.strip(),
        "street": street.strip(),
        "street2": street2.strip(),
        "city": city.strip(),
        "state": state.strip(),
        "postal_code": postal_code.strip(),
        "company": company.strip(),
        "vat_id": vat_id.strip(),
    }
    if not any(provided.values()):
        return {}

    required = ("first_name", "last_name", "email", "phone", "street", "city", "postal_code")
    missing = [name.replace("_", "-") for name in required if not provided[name]]
    normalized_country = (country or "US").strip().upper()
    if normalized_country == "US" and not provided["state"]:
        missing.append("state")
    if missing:
        raise click.ClickException(
            "Shipping address is incomplete. Missing: "
            + ", ".join(missing)
            + ". Provide the full shipping contact/address or omit all shipping fields."
        )
    if "@" not in provided["email"]:
        raise click.ClickException("Shipping email must be a valid email address.")

    address = {
        "first_name": provided["first_name"],
        "last_name": provided["last_name"],
        "email": provided["email"],
        "phone": provided["phone"],
        "street": provided["street"],
        "city": provided["city"],
        "postal_code": provided["postal_code"],
        "country": normalized_country,
    }
    for key in ("street2", "state", "company", "vat_id"):
        if provided[key]:
            address[key] = provided[key]
    return address


def _shipping_address_summary(address: dict[str, str]) -> str:
    from kiln.fulfillment_profiles import summarize_shipping_address

    return summarize_shipping_address(address, redact_sensitive=False)


def _save_shipping_profile_from_cli(
    shipping_address: dict[str, str],
    profile_name: str,
) -> None:
    """Save a shipping profile from an explicit CLI decision."""
    from kiln.fulfillment_profiles import save_shipping_profile

    try:
        save_shipping_profile(profile_name, shipping_address)
    except ValueError as exc:
        if "already exists" not in str(exc):
            raise click.ClickException(_plain_words.sentence(exc)) from exc
        if not click.confirm(
            f"Shipping profile '{profile_name}' already exists. Replace it?",
            default=False,
        ):
            click.echo("Shipping profile was not saved.")
            return
        save_shipping_profile(profile_name, shipping_address, overwrite=True)
    click.echo("Shipping profile saved locally.")


def _resolve_shipping_profile_save_step(
    shipping_address: dict[str, str],
    *,
    used_shipping_profile: bool,
    save_as: str,
    do_not_save: bool,
    json_mode: bool,
) -> None:
    """Ask or enforce the save-profile decision for one-shot addresses."""
    if used_shipping_profile:
        return
    profile_name = save_as.strip()
    if profile_name and do_not_save:
        raise click.ClickException(
            "Choose either --save-shipping-profile-as or --do-not-save-shipping-profile, not both."
        )
    if profile_name:
        _save_shipping_profile_from_cli(shipping_address, profile_name)
        return
    if do_not_save:
        return
    if json_mode:
        raise click.ClickException(
            "Before placing a fulfillment order, ask the user whether Kiln should "
            "save this shipping contact/address as a local profile. Then pass "
            "--save-shipping-profile-as NAME if they say yes, or "
            "--do-not-save-shipping-profile if they say no."
        )
    if not click.confirm(
        "Save this shipping contact/address as a local profile for future orders?",
        default=False,
    ):
        return
    profile_name = click.prompt("Shipping profile name", default="home").strip()
    _save_shipping_profile_from_cli(shipping_address, profile_name)


def _order_fee_tools() -> tuple[Any, Any, type[Exception]]:
    """The fee ledger, payment manager and payment error that settle Kiln's
    fee on an order, resolved before the order is placed.

    The fee is settled after the print service accepts the order, so a piece
    missing here refuses the order while nothing has been sent, instead of
    failing once an order exists.
    """
    try:
        from kiln_pro.payments.base import PaymentError
        from kiln_pro.payments.manager import PaymentManager

        from kiln.billing import BillingLedger
    except ImportError as exc:
        raise click.ClickException(
            "Kiln can't record its fee for an order on this install, so the order "
            "was not placed and nothing was sent to the print service."
        ) from exc
    from kiln.persistence import get_db

    try:
        ledger = BillingLedger(db=get_db())
    except Exception as exc:
        raise click.ClickException(
            f"Kiln couldn't open its record of fees ({_plain_words.said(exc)}), so the order was not "
            "placed and nothing was sent to the print service."
        ) from exc
    return ledger, PaymentManager, PaymentError


def _settle_order_fee(
    order_data: dict[str, Any],
    result: Any,
    ledger: Any,
    payment_manager_cls: Any,
    payment_error_cls: type[Exception],
) -> None:
    """Settle Kiln's fee on an order the print service has accepted.

    The fee is charged on the printing only (:func:`kiln.fulfillment_service.fee_basis`),
    never on the checkout total, which adds shipping and tax.

    The order exists by now, so nothing here may report it as failed: a fee
    step that cannot finish leaves the order reported as placed, with a
    warning that says the fee was not recorded.
    """
    from kiln.fulfillment_service import fee_basis, fee_taken_by_server

    # Kiln's hosted server placed the order and charged the fee itself:
    # show that fee, and record and charge nothing here.
    upstream = fee_taken_by_server(result)
    if upstream is not None:
        order_data["kiln_fee"] = upstream
        order_data["payment"] = {"status": "charged_by_kiln_server"}
        fee_now = float(upstream.get("fee_amount") or 0) + float(upstream.get("tax_amount") or 0)
        if isinstance(result.total_price, (int, float)):
            order_data["total_with_fee"] = round(float(result.total_price) + fee_now, 2)
        return
    if ledger is None:
        # The order went through Kiln's servers, which charge the fee, and
        # the reply did not say what they charged: nothing is charged here.
        order_data.setdefault("payment", {"status": "charged_by_kiln_server"})
        order_data.setdefault("warnings", []).append(
            "Kiln's servers placed this order but didn't say what fee they charged; "
            "Kiln charged nothing for it on this machine."
        )
        return
    basis = fee_basis(result)
    if basis is None:
        logger.warning("Order %s states no printing price; Kiln's fee was not worked out", result.order_id)
        order_data.setdefault("payment", {"status": "not_recorded"})
        order_data.setdefault("warnings", []).append(
            f"Order {result.order_id} was placed, but the print service didn't say what the printing "
            "costs, so Kiln didn't work out its fee (it is charged on the printing only, never on "
            f"shipping or tax). Don't place it again; check it with: kiln order status {result.order_id}"
        )
        return
    try:
        fee_calc = ledger.calculate_fee(
            basis,
            currency=result.currency,
        )
        try:
            mgr = payment_manager_cls()
            if mgr.available_rails:
                pay_result = mgr.charge_fee(result.order_id, fee_calc)
                order_data["payment"] = pay_result.to_dict()
            else:
                ledger.record_charge(result.order_id, fee_calc)
                order_data["payment"] = {"status": "no_payment_method"}
        except payment_error_cls:
            ledger.record_charge(
                result.order_id,
                fee_calc,
                payment_status="failed",
            )
            order_data["payment"] = {"status": "failed"}
        order_data["kiln_fee"] = fee_calc.to_dict()
        # What the person pays in all: the print service's checkout total
        # (printing, shipping, tax) plus Kiln's fee and any tax on it.
        order_data["total_with_fee"] = round(
            float(result.total_price) + float(fee_calc.fee_amount) + float(fee_calc.tax_amount), 2,
        )
    except Exception as exc:
        logger.warning("Order %s was placed but its fee was not recorded: %s", result.order_id, exc)
        order_data.setdefault("payment", {"status": "not_recorded"})
        order_data.setdefault("warnings", []).append(
            f"Order {result.order_id} was placed, but Kiln couldn't finish recording its fee ({_plain_words.said(exc)}). "
            f"Don't place it again; check it with: kiln order status {result.order_id}"
        )


@order.command("place")
@click.argument("quote_id")
@click.option("--shipping", "-s", "shipping_id", default="", help="Shipping option ID (from quote).")
@click.option("--shipping-profile", default="", help="Saved shipping profile name.")
@click.option("--first-name", default="", help="Shipping contact first name.")
@click.option("--last-name", default="", help="Shipping contact last name.")
@click.option("--email", default="", help="Shipping contact email.")
@click.option("--phone", default="", help="Shipping contact phone number.")
@click.option("--street", default="", help="Shipping street address.")
@click.option("--street2", default="", help="Shipping street address line 2.")
@click.option("--city", default="", help="Shipping city.")
@click.option("--state", default="", help="Shipping state/province.")
@click.option("--postal-code", default="", help="Shipping postal/ZIP code.")
@click.option("--country", default="US", help="Shipping country code.")
@click.option("--company", default="", help="Shipping company name.")
@click.option("--vat-id", default="", help="Business tax/VAT ID for billing address.")
@click.option("--preview-file", type=click.Path(exists=True), default=None, help="Model file whose rendered preview was reviewed.")
@click.option("--confirm-preview", is_flag=True, help="Confirm the rendered model preview was reviewed and approved.")
@click.option("--confirm-shipping", is_flag=True, help="Confirm the contact/shipping details were reviewed and approved.")
@click.option("--save-shipping-profile-as", default="", help="Save explicit shipping fields as a local profile after user approval.")
@click.option("--do-not-save-shipping-profile", is_flag=True, help="Confirm the user chose not to save explicit shipping fields.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def order_place(
    quote_id: str,
    shipping_id: str,
    shipping_profile: str,
    first_name: str,
    last_name: str,
    email: str,
    phone: str,
    street: str,
    street2: str,
    city: str,
    state: str,
    postal_code: str,
    country: str,
    company: str,
    vat_id: str,
    preview_file: str | None,
    confirm_preview: bool,
    confirm_shipping: bool,
    save_shipping_profile_as: str,
    do_not_save_shipping_profile: bool,
    json_mode: bool,
) -> None:
    """Place a manufacturing order from a quote.

    Requires a quote ID from 'kiln order quote'.
    """
    service = _require_order_service(json_mode)

    try:
        manual_shipping_fields = any(
            value.strip()
            for value in (
                first_name,
                last_name,
                email,
                phone,
                street,
                street2,
                city,
                state,
                postal_code,
                company,
                vat_id,
            )
        )
        if shipping_profile and manual_shipping_fields:
            raise click.ClickException(
                "Provide either --shipping-profile or explicit shipping fields, not both."
            )
        if shipping_profile:
            from kiln.fulfillment_profiles import get_shipping_profile

            shipping_address = get_shipping_profile(shipping_profile).shipping_address
        else:
            shipping_address = _build_fulfillment_shipping_address(
                first_name=first_name,
                last_name=last_name,
                email=email,
                phone=phone,
                street=street,
                street2=street2,
                city=city,
                state=state,
                postal_code=postal_code,
                country=country,
                company=company,
                vat_id=vat_id,
            )
        if not shipping_address:
            raise click.ClickException(
                "Shipping contact/address is required before placing a fulfillment order. "
                "Pass explicit shipping fields or --shipping-profile."
            )
        if not preview_file:
            raise click.ClickException(
                "Fulfillment order requires a reviewed model preview. "
                "Run `kiln preview MODEL_FILE`, show the rendered preview to the user, "
                "then rerun order place with --preview-file MODEL_FILE and --confirm-preview."
            )
        if not confirm_preview:
            raise click.ClickException(
                "Preview approval is required before placing a fulfillment order. "
                f"Review the rendered preview for {preview_file!r}, then rerun with --confirm-preview."
            )
        if not confirm_shipping:
            raise click.ClickException(
                "Shipping/contact approval is required before placing a fulfillment order. "
                f"Review: {_shipping_address_summary(shipping_address)}. "
                "Then rerun with --confirm-shipping."
            )
        _resolve_shipping_profile_save_step(
            shipping_address,
            used_shipping_profile=bool(shipping_profile),
            save_as=save_shipping_profile_as,
            do_not_save=do_not_save_shipping_profile,
            json_mode=json_mode,
        )
        provider = _get_fulfillment_provider(service)
        # Kiln's servers charge the fee when they place the order and say what
        # they charged; only a provider this machine settles with needs the
        # ledger (kiln.fulfillment_service.server_takes_fee).
        from kiln.fulfillment_service import server_takes_fee

        fee_tools = (None, None, Exception) if server_takes_fee(provider) else _order_fee_tools()
        result = provider.place_order(
            service.OrderRequest(
                quote_id=quote_id,
                shipping_option_id=shipping_id,
                shipping_address=shipping_address,
                preview_confirmed=True,
                shipping_confirmed=True,
            )
        )
    except click.ClickException:
        raise
    except FulfillmentError as exc:
        if getattr(exc, "waiting", None):
            _echo_order_waits(exc, json_mode=json_mode)
            sys.exit(1)
        click.echo(
            format_error(
                f"Failed to place order: {_plain_words.said(exc)}. Verify the quote ID from 'kiln order quote'.",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to place order: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)

    # The print service has the order now.  Nothing below may report it as
    # failed: an order that reads as failed gets placed, and paid for, twice.
    order_data = result.to_dict()
    if result.total_price and result.total_price > 0:
        _settle_order_fee(order_data, result, *fee_tools)
    # The step that is left comes first: where to pay.
    try:
        routing = _order_routing(
            provider.name, result.order_id, shipping_country=str(shipping_address.get("country") or ""),
        )
    except Exception:
        logger.warning("Could not read the print service's terms", exc_info=True)
        routing = {}
    tell = _order_words(service, "order_message", result, routing)
    if json_mode:
        order_data = {"tell_the_person": tell, **order_data} if tell else order_data
    else:
        _echo_words(tell)
    click.echo(format_order(order_data, json_mode=json_mode))


@order.command("status")
@click.argument("order_id")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def order_status(order_id: str, json_mode: bool) -> None:
    """Check the status of a fulfillment order."""
    service = _require_order_service(json_mode)
    try:
        provider = _get_fulfillment_provider(service)
        result = provider.get_order_status(order_id)
        order_data = result.to_dict()
        tell = _order_words(service, "status_message", result)
        if json_mode:
            order_data = {"tell_the_person": tell, **order_data} if tell else order_data
        else:
            _echo_words(tell)
        click.echo(format_order(order_data, json_mode=json_mode))
    except click.ClickException:
        raise
    except FulfillmentError as exc:
        click.echo(
            format_error(
                f"Failed to get order status for {order_id!r}: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to get order status for {order_id!r}: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


@order.command("cancel")
@click.argument("order_id")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def order_cancel(order_id: str, json_mode: bool) -> None:
    """Cancel a fulfillment order (if still cancellable)."""
    service = _require_order_service(json_mode)
    try:
        provider = _get_fulfillment_provider(service)
        result = provider.cancel_order(order_id)
        click.echo(format_order(result.to_dict(), json_mode=json_mode))
    except click.ClickException:
        raise
    except FulfillmentError as exc:
        from kiln.fulfillment_service import WORDED_CANCEL_REFUSALS

        code = getattr(exc, "code", None)
        if code in WORDED_CANCEL_REFUSALS:
            # Already worded for the person, with what to do next.
            click.echo(format_error(str(exc), code=code, json_mode=json_mode))
            sys.exit(1)
        click.echo(
            format_error(
                f"Failed to cancel order {order_id!r}: {_plain_words.said(exc)}. The order may no longer be cancellable.",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to cancel order {order_id!r}: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


# ---------------------------------------------------------------------------
# Consumer workflow commands — for users without printers
# ---------------------------------------------------------------------------


@order.command("recommend")
@click.argument("use_case")
@click.option("--budget", type=click.Choice(["budget", "mid", "premium"]), default=None, help="Price tier preference.")
@click.option("--weather-resistant", is_flag=True, help="Filter to weather-resistant materials.")
@click.option("--food-safe", is_flag=True, help="Filter to food-safe materials.")
@click.option("--high-detail", is_flag=True, help="Prefer high-detail materials.")
@click.option("--high-strength", is_flag=True, help="Prefer high-strength materials.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def order_recommend(
    use_case: str,
    budget: str | None,
    weather_resistant: bool,
    food_safe: bool,
    high_detail: bool,
    high_strength: bool,
    json_mode: bool,
) -> None:
    """Recommend the best material for your use case.

    USE_CASE: decorative, functional, mechanical, prototype, miniature,
    jewelry, enclosure, wearable, outdoor, food_safe.
    """
    from kiln.consumer import recommend_material

    try:
        guide = recommend_material(
            use_case,
            budget=budget,
            need_weather_resistant=weather_resistant,
            need_food_safe=food_safe,
            need_high_detail=high_detail,
            need_high_strength=high_strength,
        )
        data = guide.to_dict()
        if json_mode:
            click.echo(json.dumps({"status": "success", "data": data}, indent=2))
        else:
            click.echo(f"\n  Material Recommendation: {use_case}\n")
            click.echo(f"  Best pick: {guide.best_pick.material_name} ({guide.best_pick.technology})")
            click.echo(f"  Reason: {guide.best_pick.reason}")
            click.echo(f"  Price tier: {guide.best_pick.price_tier}")
            click.echo(f"  Provider: {guide.best_pick.recommended_provider}")
            click.echo(f"\n  {guide.explanation}\n")
            if len(guide.recommendations) > 1:
                click.echo("  Alternatives:")
                for r in guide.recommendations[1:]:
                    click.echo(f"    - {r.material_name} ({r.technology}) — {r.price_tier}: {r.reason}")
                click.echo()
    except ValueError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


@order.command("timeline")
@click.argument("technology")
@click.option("--shipping-days", type=int, default=None, help="Known shipping days from quote.")
@click.option("--quantity", "-q", default=1, help="Number of copies.")
@click.option("--country", default="", help="Country it ships to, as its two-letter code (US, DE).")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def order_timeline(
    technology: str,
    shipping_days: int | None,
    quantity: int,
    country: str,
    json_mode: bool,
) -> None:
    """Estimate order-to-delivery timeline with stage breakdown.

    TECHNOLOGY: FDM, SLA, SLS, MJF, or DMLS.

    Without --shipping-days from a quote, the time depends on the country it
    ships to: Kiln asks which one when --country is left out.
    """
    from kiln.consumer import estimate_timeline

    if shipping_days is None:
        country = _country_or_refuse(country, json_mode=json_mode)
    try:
        timeline = estimate_timeline(
            technology,
            shipping_days=shipping_days,
            quantity=quantity,
            country=country,
        )
        data = timeline.to_dict()
        if json_mode:
            click.echo(json.dumps({"status": "success", "data": data}, indent=2))
        else:
            click.echo(f"\n  Order Timeline ({technology.upper()})")
            if timeline.country:
                click.echo(f"  Ships to: {timeline.country}")
            click.echo(f"  Total: {timeline.total_days} days")
            click.echo(f"  Estimated delivery: {timeline.estimated_delivery_date}")
            click.echo(f"  Confidence: {timeline.confidence}\n")
            for stage in timeline.stages:
                click.echo(f"    [{stage.estimated_days}d] {stage.stage}: {stage.description}")
            click.echo()
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


@order.command("history")
@click.option("--limit", default=20, help="Max orders to show.")
@click.option("--provider", default="", help="Filter by provider name.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def order_history(limit: int, provider: str, json_mode: bool) -> None:
    """View past fulfillment orders."""
    service = _require_order_service(json_mode)
    try:
        history = service.get_order_history()
        orders = history.list_orders(limit=limit, provider=provider or None)
    except FulfillmentError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    data = [o.to_dict() for o in orders]
    if json_mode:
        click.echo(json.dumps({"status": "success", "data": data, "count": len(data)}, indent=2))
    else:
        if not orders:
            click.echo("\n  No fulfillment orders found.\n")
        else:
            click.echo(f"\n  Fulfillment Order History ({len(orders)} orders)\n")
            for o in orders:
                click.echo(f"    {o.order_id}  {o.status:<12}  ${o.total_price:.2f}  {o.provider}  {o.material_id}")
            click.echo()


@order.command("insurance")
@click.argument("order_value", type=float)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def order_insurance(order_value: float, json_mode: bool) -> None:
    """Show shipping insurance options for an order value.

    ORDER_VALUE: Total order value in USD.
    """
    service = _require_order_service(json_mode)
    try:
        options = service.get_insurance_options(order_value)
    except FulfillmentError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    data = [o.to_dict() for o in options]
    if json_mode:
        click.echo(json.dumps({"status": "success", "data": data}, indent=2))
    else:
        click.echo(f"\n  Shipping Insurance Options (order: ${order_value:.2f})\n")
        for o in options:
            price_str = f"${o.price:.2f}" if o.price > 0 else "Free"
            click.echo(f"    [{o.tier.value}] {o.name} — {price_str}")
            click.echo(f"      {o.description}")
        click.echo()


# ---------------------------------------------------------------------------
# queue
# ---------------------------------------------------------------------------


@cli.group()
def queue() -> None:
    """Manage the print job queue.

    Submit, monitor, list, and cancel print jobs in the queue.
    Free tier: up to 10 queued jobs.  Pro: unlimited queue depth.
    """


@queue.command("submit")
@click.argument("file")
@click.option("--printer", default=None, help="Target printer name (omit for auto-dispatch).")
@click.option("--priority", default=0, type=int, help="Job priority (higher = first, default 0).")
@click.option(
    "--idempotency-key",
    default=None,
    help=(
        "One-time key so a retried submit returns the original job "
        "instead of queueing a duplicate (same key + same details = "
        "same job)."
    ),
)
@click.option(
    "--preview-token", "preview_token", default=None,
    help="Preview sign-off token from issue_preview_token for FILE. A queued print starts later with nobody to ask, so it is asked about now.",
)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def queue_submit_cmd(
    file: str,
    printer: str | None,
    priority: int,
    idempotency_key: str | None,
    preview_token: str | None,
    json_mode: bool,
) -> None:
    """Submit a print job to the queue.

    FILE is the G-code file name (must already exist on the printer).
    Free tier: up to 10 queued jobs.  Pro: unlimited.
    """
    try:
        from kiln.machine_repairs import queue_refusal
        from kiln.plugins.queue_tools import submit_job as _submit_job

        # A printer the person marked needs repair is out of the queue: said
        # before the person at the terminal is asked to approve the print.
        if refused := queue_refusal(printer):
            click.echo(format_error(refused["reason"], code=refused["code"], json_mode=json_mode))
            sys.exit(1)
        if not preview_token:
            # The file is on the printer, so there is nothing to draw; a
            # person at the terminal is told so and asked.  The yes is
            # recorded where submit_job's own gate reads it.  Nobody at the
            # terminal: submit_job refuses, naming the token it wants.
            from kiln.cli.print_gate import confirm_print_at_terminal

            confirm_print_at_terminal(
                tool="kiln queue submit", file_path=file, printer_name=printer, json_mode=json_mode,
            )
        result = _submit_job(
            file_name=file,
            printer_name=printer,
            priority=priority,
            idempotency_key=idempotency_key,
            preview_token=preview_token,
        )
        if not result.get("success"):
            click.echo(
                format_error(
                    result.get("error", "Unknown error"),
                    code=result.get("code", "ERROR"),
                    json_mode=json_mode,
                )
            )
            sys.exit(1)

        click.echo(format_response("success", data=result, json_mode=json_mode))
    except ValueError as exc:
        click.echo(
            format_error(
                f"Failed to submit job for '{file}': {_plain_words.said(exc)}. Use 'kiln files' to list available files.",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to submit job for '{file}': {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


@queue.command("status")
@click.argument("job_id")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def queue_status_cmd(job_id: str, json_mode: bool) -> None:
    """Check the status of a specific job.

    JOB_ID is the ID returned by 'kiln queue submit'.
    """
    try:
        from kiln.plugins.queue_tools import job_status as _job_status

        result = _job_status(job_id)
        if not result.get("success"):
            click.echo(
                format_error(
                    result.get("error", "Unknown error"),
                    code=result.get("code", "ERROR"),
                    json_mode=json_mode,
                )
            )
            sys.exit(1)

        click.echo(format_job_detail(result.get("job", {}), json_mode=json_mode))
    except ValueError as exc:
        click.echo(
            format_error(
                f"Failed to get job status for {job_id!r}: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to get job status for {job_id!r}: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


@queue.command("list")
@click.option(
    "--status",
    "-s",
    "filter_status",
    default=None,
    type=click.Choice(["completed", "failed", "cancelled"]),
    help="Filter by job status.",
)
@click.option("--limit", "-n", default=20, type=int, help="Max records (default 20).")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def queue_list_cmd(filter_status: str | None, limit: int, json_mode: bool) -> None:
    """List jobs in the queue with optional status filter."""
    try:
        if filter_status:
            from kiln.plugins.queue_tools import job_history as _job_history

            result = _job_history(limit=limit, status=filter_status)
        else:
            from kiln.plugins.queue_tools import queue_summary as _queue_summary

            result = _queue_summary()

        if not result.get("success"):
            click.echo(
                format_error(
                    result.get("error", "Unknown error"),
                    code=result.get("code", "ERROR"),
                    json_mode=json_mode,
                )
            )
            sys.exit(1)

        if filter_status:
            click.echo(format_history(result.get("jobs", []), json_mode=json_mode))
        else:
            click.echo(format_queue_summary(result, json_mode=json_mode))
    except ValueError as exc:
        click.echo(
            format_error(
                f"Failed to list queue: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to list queue: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


@queue.command("cancel")
@click.argument("job_id")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def queue_cancel_cmd(job_id: str, json_mode: bool) -> None:
    """Cancel a job that is still waiting in the queue.

    JOB_ID is the ID returned by 'kiln queue submit'.  To stop a print the
    machine has already started, use 'kiln cancel' instead.
    """
    try:
        from kiln.plugins.queue_tools import cancel_queued_job as _cancel_queued_job

        result = _cancel_queued_job(job_id)
        if not result.get("success"):
            click.echo(
                format_error(
                    result.get("error", "Unknown error"),
                    code=result.get("code", "ERROR"),
                    json_mode=json_mode,
                )
            )
            sys.exit(1)

        click.echo(format_response("success", data=result, json_mode=json_mode))
    except ValueError as exc:
        click.echo(
            format_error(
                f"Failed to cancel job {job_id!r}: {_plain_words.said(exc)}. Only queued or running jobs can be cancelled.",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to cancel job {job_id!r}: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


@queue.command("clear")
@click.option("--printer", "-p", default=None, help="Only clear jobs queued for this printer.")
@click.option("--dry-run", is_flag=True, help="Preview which jobs would be cancelled without cancelling any.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def queue_clear_cmd(printer: str | None, dry_run: bool, json_mode: bool) -> None:
    """Cancel all queued jobs at once (bulk sibling of 'kiln queue cancel').

    Clears every job in the QUEUED state immediately. Pass --printer to scope
    the sweep to one printer, or --dry-run to preview what would be cancelled
    without changing anything. A running print is never cancelled.
    """
    try:
        from kiln.plugins.queue_tools import cancel_queued_jobs as _cancel_queued_jobs

        result = _cancel_queued_jobs(printer_name=printer, dry_run=dry_run)
        if not result.get("success"):
            click.echo(
                format_error(
                    result.get("error", "Unknown error"),
                    code=result.get("code", "ERROR"),
                    json_mode=json_mode,
                )
            )
            sys.exit(1)

        if json_mode:
            click.echo(format_response("success", data=result, json_mode=True))
            return

        click.echo(result["message"])
        cancelled = result.get("count", 0)
        skipped = result.get("skipped", [])
        verb = "would be cancelled" if result.get("dry_run") else "cancelled"
        summary = f"{cancelled} queued job(s) {verb}"
        if skipped:
            summary += f", {len(skipped)} skipped"
        summary += "."
        click.echo(summary)
    except ValueError as exc:
        click.echo(
            format_error(
                f"Failed to clear the queue: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to clear the queue: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


# ---------------------------------------------------------------------------
# ingest (watch-folder handoff)
# ---------------------------------------------------------------------------


@cli.group()
def ingest() -> None:
    """Watch a folder for printable files and optionally auto-submit them."""


@ingest.command("watch")
@click.option(
    "--dir",
    "watch_dir",
    required=True,
    type=click.Path(exists=True, file_okay=False, dir_okay=True),
    help="Directory to watch for printable files.",
)
@click.option("--interval", default=2.0, show_default=True, help="Polling interval in seconds.")
@click.option("--once", is_flag=True, help="Run one scan cycle and exit.")
@click.option(
    "--auto-queue",
    is_flag=True,
    help="Opt in to automatic queue/dispatch behavior (default is detect-only).",
)
@click.option(
    "--printer",
    default=None,
    help="Printer to send files to. Omit to route across every configured printer (Kiln Business).",
)
@click.option(
    "--material",
    "-m",
    default=None,
    type=click.Choice(_MATERIAL_CHOICES, case_sensitive=False),
    help="The plastic to pick a printer for. Left out, Kiln assumes PLA and says so.",
)
@click.option(
    "--state-file",
    default=None,
    type=click.Path(dir_okay=False, file_okay=True, path_type=str),
    help="Optional JSON state file for restart-safe ingest tracking.",
)
@click.option(
    "--min-stable-seconds",
    default=0.0,
    show_default=True,
    type=float,
    help="Require files to be stable for this many seconds before ingest.",
)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON (requires --once).")
def ingest_watch_cmd(
    watch_dir: str,
    interval: float,
    once: bool,
    auto_queue: bool,
    printer: str | None,
    material: str | None,
    state_file: str | None,
    min_stable_seconds: float,
    json_mode: bool,
) -> None:
    """Watch a folder and detect new printable files for Kiln workflows."""
    if json_mode and not once:
        click.echo(
            format_error(
                "--json is supported only with --once for ingest watch.",
                code="INVALID_ARGS",
                json_mode=True,
            )
        )
        sys.exit(1)

    watch_path = Path(watch_dir).expanduser().resolve()
    if not watch_path.is_dir():
        click.echo(
            format_error(
                f"Watch directory is not valid: {watch_path}",
                code="INVALID_ARGS",
                json_mode=json_mode,
            )
        )
        sys.exit(1)

    from kiln.named_plastic import KILN_ASSUMED, or_assumed, say_when_assumed

    material_type = or_assumed(_normalize_material_type(material))
    if auto_queue and not material and not json_mode:
        click.echo(KILN_ASSUMED)
    state_path: Path | None = None
    if state_file:
        state_path = Path(state_file).expanduser().resolve()
    seen: dict[str, float] = {}
    if state_path:
        seen = _load_ingest_seen_state(state_path)
    pending: dict[str, deque[Path]] = {}
    adapters: dict[str, Any] = {}
    adapter_errors: list[str] = []
    queued: list[dict[str, Any]] = []
    dispatched: list[dict[str, Any]] = []
    errors: list[str] = []

    if auto_queue:
        adapters, adapter_errors = _load_fleet_adapters(printer_filter=printer)
        errors.extend(adapter_errors)
        if not adapters:
            click.echo(
                format_error(
                    "No valid printers available for auto-queue mode. "
                    "Use detect-only mode or fix printer config.",
                    code="NO_PRINTERS",
                    json_mode=json_mode,
                )
            )
            sys.exit(1)
        _refuse_a_watcher_over_every_printer(list(adapters), json_mode)
        pending = {name: deque() for name in adapters}
        # The watcher exists to start prints nobody previews.  The flag is
        # not the consent — an agent can type a flag — so the person is
        # asked once, in person, before it arms; every start it then makes
        # is granted below as resting on that answer.
        from kiln.cli.print_gate import confirm_standing_auto_print_at_terminal

        confirm_standing_auto_print_at_terminal(
            tool="kiln ingest watch --auto-queue",
            scope=(
                f"Every printable file that lands in {watch_dir} will be sent to "
                + ", ".join(sorted(adapters))
            ),
            json_mode=json_mode,
        )

    from kiln import plate_state
    from kiln.scheduler import PERSON_NOW_CODES, START_WAIT_CODES, plate_wait_sentence

    waiting: list[dict[str, Any]] = []
    plate_said: dict[str, tuple[str, str, str]] = {}
    #: The file the start step held on each printer: (the file, its name on
    #: the printer, the start step's code, when).  It keeps its place.
    held_by_rule: dict[str, tuple[Path, str, str, float]] = {}

    def _tell(line: str) -> None:
        """What went wrong, kept for ``--json`` and said once as it happens."""
        if line in errors:
            return
        errors.append(line)
        if not json_mode:
            click.echo(line)

    if adapter_errors and not json_mode:
        for line in adapter_errors:
            click.echo(line)

    def _dispatch_pending() -> None:
        if not auto_queue:
            return
        for printer_name, queue_items in pending.items():
            if not queue_items:
                continue
            estop_status = _emergency_latch_status(printer_name)
            if estop_status and bool(estop_status.get("latched")):
                _tell(_emergency_block_message(printer_name, estop_status))
                continue
            adapter = adapters[printer_name]
            try:
                state = adapter.get_state()
                status = str(getattr(getattr(state, "state", None), "value", "unknown")).lower()
            except Exception as exc:
                _tell(f"{printer_name}: state check failed ({_plain_words.said(exc)})")
                continue

            if status != "idle":
                continue

            local_path = queue_items[0]
            if not local_path.exists():
                queue_items.popleft()
                held_by_rule.pop(printer_name, None)
                _tell(f"{printer_name}: file disappeared before dispatch ({local_path})")
                continue
            hold = held_by_rule.get(printer_name)
            if hold is not None and hold[0] == local_path and not _watch_hold_released(adapter, printer_name, hold):
                continue

            # The plate, before anything is sent.  A dropped file starts with
            # the maker's own start sequence, which drives the head across the
            # plate at a few millimeters, so a part the last print left there
            # is hit.  The file keeps its place and is asked about again every
            # cycle; the wait is said once per plate.
            held = plate_state.start_hold(adapter, file_name=local_path.name, local_path=str(local_path))
            if held is not None:
                code, plate = held
                said = (code, plate_state.fingerprint(plate), str(plate.since or ""))
                if plate_said.get(printer_name) != said:
                    plate_said[printer_name] = said
                    sentence = plate_wait_sentence(
                        local_path.name, [printer_name], plate, code=code,
                        camera=bool(plate_state.knows_a_camera(adapter)),
                    )
                    waiting.append({"printer": printer_name, "file": str(local_path), "code": code, "sentence": sentence})
                    if not json_mode:
                        click.echo(f"Waiting: {sentence}")
                continue

            try:
                upload_result = adapter.upload_file(str(local_path))
                if not upload_result.success:
                    queue_items.popleft()
                    held_by_rule.pop(printer_name, None)
                    _tell(
                        f"{printer_name}: upload failed for {local_path.name} ({upload_result.message or 'unknown'})"
                    )
                    continue

                remote_name = upload_result.file_name or local_path.name
                # The person who armed the watcher said yes to this, once,
                # in person (or the audited switch did).  Said so, where the
                # adapter template looks.
                from kiln.print_signoff import SOURCE_STANDING_OPT_IN, grant

                grant("kiln ingest-watch", remote_name, printer_name, source=SOURCE_STANDING_OPT_IN)
                # An unconfirmed start is not a failed one: dropping the job
                # here would leave a running print with nothing tracking it.
                # The dropped file is named, so the rules that read the file
                # read it on a printer that cannot hand it back.
                sent_at = time.monotonic()
                from kiln import print_asked_from

                with print_asked_from.asked_by(print_asked_from.WATCHED_FOLDER):
                    start_result = adapter.start_print(remote_name, local_file_path=str(local_path))
                code = str(getattr(start_result, "code", "") or "")
                if not getattr(start_result, "success", False) and code in START_WAIT_CODES:
                    # Held for what the person said about the printer, as the
                    # queue holds it: the file keeps its place, the start
                    # step's own sentence is said once, and it is offered again.
                    if hold is None or hold[0] != local_path or hold[2] != code:
                        sentence = str(getattr(start_result, "message", "") or "")
                        waiting.append({"printer": printer_name, "file": str(local_path), "code": code, "sentence": sentence})
                        if not json_mode:
                            click.echo(f"Waiting: {sentence}")
                    held_by_rule[printer_name] = (local_path, remote_name, code, time.monotonic())
                    continue
                held_by_rule.pop(printer_name, None)
                if code in PERSON_NOW_CODES and getattr(start_result, "refused_before_send", False):
                    # Only a person can start it: said once, and the printer
                    # goes on to the next file.
                    queue_items.popleft()
                    _tell(f"{printer_name}: {getattr(start_result, 'message', '') or code}")
                    continue
                start_verdict = resolve_print_start(
                    adapter, start_result, sent_at=sent_at,
                    file_name=remote_name,
                )
                if not start_verdict.ok:
                    queue_items.popleft()
                    _tell(
                        f"{printer_name}: start failed for {remote_name} ({start_verdict.message or 'unknown'})"
                    )
                    continue
                # Nobody is at the keyboard: what Kiln's servers offer now is
                # kept for the person's next reply in their AI app.
                from kiln.printer_added import print_started as _offer_as_print_starts

                _offer_as_print_starts(adapter, remote_name)

                queue_items.popleft()
                dispatched.append(
                    {
                        "printer": printer_name,
                        "file": str(local_path),
                        "remote_file": remote_name,
                        **({"spool": start_verdict.spool} if start_verdict.spool else {}),
                    }
                )
                if not json_mode:
                    click.echo(f"Dispatched: {local_path.name} -> {printer_name}")
                    if start_verdict.spool:
                        click.echo(start_verdict.spool)
            except Exception as exc:
                queue_items.popleft()
                held_by_rule.pop(printer_name, None)
                _tell(f"{printer_name}: dispatch failed for {local_path.name} ({_plain_words.said(exc)})")

    def _enqueue_detected(paths: list[Path]) -> None:
        for path in paths:
            if not auto_queue:
                if not json_mode:
                    click.echo(f"Detected: {path.name}")
                continue

            file_ext = path.suffix.lower()
            pending_counts = {name: len(items) for name, items in pending.items()}
            # A dropped file that is a print of a kept version is routed by
            # each machine's results with it, the same way route_print_job is.
            from kiln.auto_record_hook import version_of_print_file

            version_id = version_of_print_file(str(path))
            candidates = _collect_routing_candidates(
                adapters=adapters,
                material=material_type,
                pending_counts=pending_counts,
                file_extension=file_ext,
                version_id=version_id,
            )
            chosen, routing_data, route_error = _route_printer_for_job(
                material=material_type,
                candidates=candidates,
                version_id=version_id,
                file_path=str(path),
                adapters=adapters,
            )
            if route_error or not chosen:
                _tell(f"{path.name}: {route_error or 'no routing candidate'}")
                continue

            from kiln import several_filaments

            if refused := several_filaments.queue_refusal(adapters.get(chosen), path.name, str(path)):
                _tell(f"{chosen}: {refused['reason']}")
                continue
            pending[chosen].append(path)
            row = {
                "file": str(path),
                "printer": chosen,
            }
            # Why the router chose it, in the sentence its routing document
            # carries for the pick.
            if routing_data and routing_data.get("why"):
                row["why"] = routing_data["why"]
            queued.append(row)
            if not json_mode:
                click.echo(f"Queued: {path.name} -> {chosen}")

    def _scan_cycle() -> list[Path]:
        try:
            detected = _scan_ingest_directory(watch_path, seen)
            detected = _filter_stable_ingest_files(
                detected,
                seen=seen,
                min_stable_seconds=max(0.0, float(min_stable_seconds)),
            )
        except Exception as exc:
            _tell(f"scan: {_plain_words.said(exc)}")
            return []
        _enqueue_detected(detected)
        _dispatch_pending()
        if state_path:
            try:
                _save_ingest_seen_state(state_path, watch_path, seen)
            except Exception as exc:
                _tell(f"state: {_plain_words.said(exc)}")
        return detected

    if not json_mode:
        mode = "auto-queue" if auto_queue else "detect-only"
        click.echo(f"Watching {watch_path} ({mode})")
        click.echo(f"File types: {', '.join(_INGEST_EXTENSIONS)}")
        click.echo(f"Stability window: {max(0.0, float(min_stable_seconds)):.1f}s")
        if auto_queue and printer:
            click.echo(f"Fixed printer: {printer}")
        if state_path:
            click.echo(f"State file: {state_path}")

    detected_all: list[str] = []

    try:
        if once:
            detected = _scan_cycle()
            detected_all.extend(str(p) for p in detected)
        else:
            while True:
                detected = _scan_cycle()
                detected_all.extend(str(p) for p in detected)
                time.sleep(max(0.2, float(interval)))
    except KeyboardInterrupt:
        if json_mode:
            pass
        else:
            click.echo("\nStopped ingest watcher.")

    if json_mode:
        payload = {
            "watch_dir": str(watch_path),
            "mode": "auto_queue" if auto_queue else "detect_only",
            "material": material_type,
            "state_file": str(state_path) if state_path else None,
            "min_stable_seconds": max(0.0, float(min_stable_seconds)),
            "detected": detected_all,
            "queued": queued,
            "dispatched": dispatched,
            "waiting": waiting,
            "errors": errors,
            "pending": {name: [str(p) for p in items] for name, items in pending.items()},
        }
        if auto_queue:
            say_when_assumed(material, payload)
        click.echo(format_response("success", data=payload, json_mode=True))


@ingest.group("service")
def ingest_service_group() -> None:
    """Manage ingest watcher as an explicit background service."""


@ingest_service_group.command("install")
@click.option(
    "--dir",
    "watch_dir",
    required=True,
    type=click.Path(exists=True, file_okay=False, dir_okay=True),
    help="Directory to watch for printable files.",
)
@click.option("--interval", default=2.0, show_default=True, help="Polling interval in seconds.")
@click.option(
    "--auto-queue",
    is_flag=True,
    help="Opt in to automatic queue/dispatch behavior (default is detect-only).",
)
@click.option(
    "--printer",
    default=None,
    help="Printer to send files to. Omit to route across every configured printer (Kiln Business).",
)
@click.option(
    "--material",
    "-m",
    default=None,
    type=click.Choice(_MATERIAL_CHOICES, case_sensitive=False),
    help="The plastic to pick a printer for. Left out, Kiln assumes PLA and says so.",
)
@click.option(
    "--min-stable-seconds",
    default=2.0,
    show_default=True,
    type=float,
    help="Require files to be stable for this many seconds before ingest.",
)
@click.option(
    "--state-file",
    default=None,
    type=click.Path(dir_okay=False, file_okay=True, path_type=str),
    help="Optional JSON state file for restart-safe ingest tracking.",
)
@click.option(
    "--config-path",
    default=None,
    type=click.Path(dir_okay=False, file_okay=True, path_type=str),
    help="Optional path for ingest service configuration.",
)
@click.option("--force", is_flag=True, help="Overwrite existing service config when not running.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def ingest_service_install_cmd(
    watch_dir: str,
    interval: float,
    auto_queue: bool,
    printer: str | None,
    material: str | None,
    min_stable_seconds: float,
    state_file: str | None,
    config_path: str | None,
    force: bool,
    json_mode: bool,
) -> None:
    """Install or update background ingest service configuration."""
    if interval <= 0:
        click.echo(format_error("Interval must be > 0.", code="INVALID_ARGS", json_mode=json_mode))
        sys.exit(1)
    if min_stable_seconds < 0:
        click.echo(format_error("min-stable-seconds must be >= 0.", code="INVALID_ARGS", json_mode=json_mode))
        sys.exit(1)

    watch_path = Path(watch_dir).expanduser().resolve()
    if not watch_path.is_dir():
        click.echo(
            format_error(
                f"Watch directory is not valid: {watch_path}",
                code="INVALID_ARGS",
                json_mode=json_mode,
            )
        )
        sys.exit(1)

    if auto_queue and not printer:
        _refuse_a_watcher_over_every_printer(_list_configured_printer_names(), json_mode)

    cfg_path = _resolve_service_config_path(config_path)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)

    existing_cfg = _read_json_file(cfg_path, default={})
    if cfg_path.exists() and existing_cfg:
        existing_pid_path, _, _ = _resolve_service_sidecar_paths(cfg_path, existing_cfg)
        existing_pid = _read_pid_file(existing_pid_path)
        if existing_pid and _is_pid_running(existing_pid):
            click.echo(
                format_error(
                    "Ingest service is running. Stop it before reinstalling config.",
                    code="SERVICE_RUNNING",
                    json_mode=json_mode,
                )
            )
            sys.exit(1)
        if not force:
            click.echo(
                format_error(
                    f"Service config already exists at {cfg_path}. Use --force to overwrite.",
                    code="ALREADY_EXISTS",
                    json_mode=json_mode,
                )
            )
            sys.exit(1)

    cfg_dir = cfg_path.parent
    state_path = Path(state_file).expanduser().resolve() if state_file else (cfg_dir / "watch_state.json").resolve()
    pid_path = (cfg_dir / "service.pid").resolve()
    log_path = (cfg_dir / "service.log").resolve()
    material_type = _normalize_material_type(material) or ""

    payload: dict[str, Any] = {
        "watch_dir": str(watch_path),
        "interval": float(interval),
        "auto_queue": bool(auto_queue),
        "printer": (printer or "").strip(),
        "material": material_type,
        "min_stable_seconds": float(min_stable_seconds),
        "state_file": str(state_path),
        "pid_file": str(pid_path),
        "log_file": str(log_path),
        "installed_at": time.time(),
    }
    try:
        _write_json_file(cfg_path, payload)
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to write service config: {_plain_words.said(exc)}",
                code="SERVICE_INSTALL_FAILED",
                json_mode=json_mode,
            )
        )
        sys.exit(1)

    if json_mode:
        click.echo(
            format_response(
                "success",
                data={
                    "config_path": str(cfg_path),
                    "mode": "auto_queue" if auto_queue else "detect_only",
                    "watch_dir": str(watch_path),
                    "state_file": str(state_path),
                    "log_file": str(log_path),
                    "pid_file": str(pid_path),
                },
                json_mode=True,
            )
        )
        return

    click.echo("Installed ingest service configuration.")
    click.echo(f"  Config: {cfg_path}")
    click.echo(f"  Watch:  {watch_path}")
    click.echo(f"  Mode:   {'auto-queue' if auto_queue else 'detect-only'}")
    click.echo(f"  State:  {state_path}")
    click.echo(f"  Logs:   {log_path}")


@ingest_service_group.command("start")
@click.option(
    "--config-path",
    default=None,
    type=click.Path(dir_okay=False, file_okay=True, path_type=str),
    help="Optional path for ingest service configuration.",
)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def ingest_service_start_cmd(config_path: str | None, json_mode: bool) -> None:
    """Start ingest watcher service in the background."""
    cfg_path = _resolve_service_config_path(config_path)
    if not cfg_path.exists():
        click.echo(
            format_error(
                f"Service config not found: {cfg_path}. Run `kiln ingest service install` first.",
                code="SERVICE_NOT_INSTALLED",
                json_mode=json_mode,
            )
        )
        sys.exit(1)

    cfg = _read_json_file(cfg_path, default={})
    watch_dir = str(cfg.get("watch_dir", "")).strip()
    if not watch_dir:
        click.echo(
            format_error(
                "Service config is missing watch_dir.",
                code="SERVICE_CONFIG_INVALID",
                json_mode=json_mode,
            )
        )
        sys.exit(1)

    watch_path = Path(watch_dir).expanduser().resolve()
    if not watch_path.is_dir():
        click.echo(
            format_error(
                f"Configured watch directory does not exist: {watch_path}",
                code="SERVICE_CONFIG_INVALID",
                json_mode=json_mode,
            )
        )
        sys.exit(1)

    try:
        interval = float(cfg.get("interval", 2.0))
    except (TypeError, ValueError):
        interval = 2.0
    if interval <= 0:
        interval = 2.0

    try:
        min_stable_seconds = float(cfg.get("min_stable_seconds", 2.0))
    except (TypeError, ValueError):
        min_stable_seconds = 2.0
    if min_stable_seconds < 0:
        min_stable_seconds = 0.0

    auto_queue = _coerce_bool(cfg.get("auto_queue", False))
    printer = str(cfg.get("printer", "")).strip()
    material = _normalize_material_type(str(cfg.get("material") or "")) or ""
    pid_path, log_path, state_path = _resolve_service_sidecar_paths(cfg_path, cfg)

    existing_pid = _read_pid_file(pid_path)
    if existing_pid and _is_pid_running(existing_pid):
        click.echo(
            format_error(
                f"Ingest service already running (pid={existing_pid}).",
                code="SERVICE_RUNNING",
                json_mode=json_mode,
            )
        )
        sys.exit(1)

    if existing_pid and not _is_pid_running(existing_pid):
        with contextlib.suppress(Exception):
            pid_path.unlink(missing_ok=True)

    cfg.update(
        {
            "watch_dir": str(watch_path),
            "interval": float(interval),
            "auto_queue": bool(auto_queue),
            "printer": printer,
            "material": material,
            "min_stable_seconds": float(min_stable_seconds),
            "pid_file": str(pid_path),
            "log_file": str(log_path),
            "state_file": str(state_path),
            "last_start_attempt_at": time.time(),
        }
    )
    _write_json_file(cfg_path, cfg)

    cmd = _build_ingest_watch_command(cfg)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        with log_path.open("a", encoding="utf-8") as log_file:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            log_file.write(f"\n[{stamp}] starting ingest service\n")
            log_file.flush()
            # The service goes on to serve whoever drops a file later, so it
            # is no app's own work, whatever shell started it.
            from kiln.agent_host import APP_ENV, NO_APP

            proc = run_program.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=log_file,
                start_new_session=True,
                env={**os.environ, APP_ENV: NO_APP},
            )
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to launch ingest service: {_plain_words.said(exc)}",
                code="SERVICE_START_FAILED",
                json_mode=json_mode,
            )
        )
        sys.exit(1)

    pid_path.write_text(f"{proc.pid}\n", encoding="utf-8")
    time.sleep(0.4)
    if proc.poll() is not None:
        pid_path.unlink(missing_ok=True)
        tail = _tail_text(log_path, max_lines=30)
        message = f"Ingest service exited immediately with code {proc.returncode}."
        if tail:
            message = f"{message}\nRecent logs:\n{tail}"
        click.echo(format_error(message, code="SERVICE_START_FAILED", json_mode=json_mode))
        sys.exit(1)

    cfg["last_started_at"] = time.time()
    cfg["last_started_pid"] = proc.pid
    _write_json_file(cfg_path, cfg)

    payload = {
        "running": True,
        "pid": proc.pid,
        "config_path": str(cfg_path),
        "log_file": str(log_path),
        "state_file": str(state_path),
        "mode": "auto_queue" if auto_queue else "detect_only",
        "command": cmd,
    }
    from kiln.named_plastic import KILN_ASSUMED, say_when_assumed

    if auto_queue:
        say_when_assumed(material, payload)
    if json_mode:
        click.echo(format_response("success", data=payload, json_mode=True))
        return

    click.echo(f"Ingest service started (pid={proc.pid}).")
    if auto_queue and not material:
        click.echo(f"  {KILN_ASSUMED}")
    click.echo(f"  Config: {cfg_path}")
    click.echo(f"  Logs:   {log_path}")
    click.echo(f"  State:  {state_path}")


@ingest_service_group.command("stop")
@click.option(
    "--config-path",
    default=None,
    type=click.Path(dir_okay=False, file_okay=True, path_type=str),
    help="Optional path for ingest service configuration.",
)
@click.option(
    "--timeout",
    default=8.0,
    show_default=True,
    type=float,
    help="Seconds to wait for graceful shutdown before force-kill.",
)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def ingest_service_stop_cmd(config_path: str | None, timeout: float, json_mode: bool) -> None:
    """Stop the background ingest watcher service."""
    cfg_path = _resolve_service_config_path(config_path)
    cfg = _read_json_file(cfg_path, default={}) if cfg_path.exists() else {}
    pid_path, log_path, _ = _resolve_service_sidecar_paths(cfg_path, cfg)
    pid = _read_pid_file(pid_path)

    if not pid:
        payload = {
            "running": False,
            "stopped": False,
            "reason": "not_running",
            "config_path": str(cfg_path),
            "pid_file": str(pid_path),
        }
        if json_mode:
            click.echo(format_response("success", data=payload, json_mode=True))
        else:
            click.echo("Ingest service is not running.")
        return

    if not _is_pid_running(pid):
        pid_path.unlink(missing_ok=True)
        payload = {
            "running": False,
            "stopped": False,
            "reason": "stale_pid_removed",
            "pid": pid,
            "pid_file": str(pid_path),
        }
        if json_mode:
            click.echo(format_response("success", data=payload, json_mode=True))
        else:
            click.echo(f"Removed stale ingest service pid file (pid={pid}).")
        return

    forced = False
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pid_path.unlink(missing_ok=True)
        if json_mode:
            click.echo(
                format_response(
                    "success",
                    data={"running": False, "stopped": True, "pid": pid, "forced": False},
                    json_mode=True,
                )
            )
        else:
            click.echo("Ingest service stopped.")
        return
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to signal ingest service pid {pid}: {_plain_words.said(exc)}",
                code="SERVICE_STOP_FAILED",
                json_mode=json_mode,
            )
        )
        sys.exit(1)

    deadline = time.time() + max(0.5, timeout)
    while time.time() < deadline:
        if not _is_pid_running(pid):
            break
        time.sleep(0.2)

    if _is_pid_running(pid):
        forced = True
        kill_signal = getattr(signal, "SIGKILL", signal.SIGTERM)
        try:
            os.kill(pid, kill_signal)
        except Exception as exc:
            click.echo(
                format_error(
                    f"Failed to force-stop ingest service pid {pid}: {_plain_words.said(exc)}",
                    code="SERVICE_STOP_FAILED",
                    json_mode=json_mode,
                )
            )
            sys.exit(1)
        time.sleep(0.2)

    if _is_pid_running(pid):
        click.echo(
            format_error(
                f"Ingest service pid {pid} is still running after stop attempt.",
                code="SERVICE_STOP_FAILED",
                json_mode=json_mode,
            )
        )
        sys.exit(1)

    pid_path.unlink(missing_ok=True)
    payload = {
        "running": False,
        "stopped": True,
        "pid": pid,
        "forced": forced,
        "log_file": str(log_path),
    }
    if json_mode:
        click.echo(format_response("success", data=payload, json_mode=True))
        return

    click.echo(f"Ingest service stopped (pid={pid}).")
    if forced:
        click.echo("  Shutdown required force-kill after timeout.")


@ingest_service_group.command("status")
@click.option(
    "--config-path",
    default=None,
    type=click.Path(dir_okay=False, file_okay=True, path_type=str),
    help="Optional path for ingest service configuration.",
)
@click.option("--tail-lines", default=20, show_default=True, type=int, help="Number of recent log lines to include.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def ingest_service_status_cmd(config_path: str | None, tail_lines: int, json_mode: bool) -> None:
    """Show ingest service install/runtime status."""
    cfg_path = _resolve_service_config_path(config_path)
    cfg_exists = cfg_path.exists()
    cfg = _read_json_file(cfg_path, default={}) if cfg_exists else {}
    pid_path, log_path, state_path = _resolve_service_sidecar_paths(cfg_path, cfg)

    pid = _read_pid_file(pid_path)
    running = bool(pid and _is_pid_running(pid))
    stale_pid = bool(pid and not running)
    mode = "auto_queue" if _coerce_bool(cfg.get("auto_queue", False)) else "detect_only"
    seen_entries = len(_load_ingest_seen_state(state_path))
    tail = _tail_text(log_path, max_lines=max(0, tail_lines)) if tail_lines > 0 else ""

    payload = {
        "installed": cfg_exists,
        "running": running,
        "stale_pid": stale_pid,
        "pid": pid if running else None,
        "config_path": str(cfg_path),
        "watch_dir": str(cfg.get("watch_dir", "")).strip() or None,
        "mode": mode,
        "interval": cfg.get("interval", 2.0),
        "min_stable_seconds": cfg.get("min_stable_seconds", 2.0),
        "state_file": str(state_path),
        "state_seen_entries": seen_entries,
        "pid_file": str(pid_path),
        "log_file": str(log_path),
        "log_tail": tail,
    }
    if json_mode:
        click.echo(format_response("success", data=payload, json_mode=True))
        return

    if not cfg_exists:
        click.echo(f"Ingest service is not installed. Expected config: {cfg_path}")
        return

    status_label = "running" if running else "stopped"
    if stale_pid:
        status_label = "stopped (stale pid file)"
    click.echo(f"Ingest service: {status_label}")
    click.echo(f"  Config: {cfg_path}")
    click.echo(f"  Watch:  {payload['watch_dir'] or '-'}")
    click.echo(f"  Mode:   {'auto-queue' if mode == 'auto_queue' else 'detect-only'}")
    click.echo(f"  State:  {state_path} ({seen_entries} tracked entries)")
    click.echo(f"  Logs:   {log_path}")
    if running and pid:
        click.echo(f"  PID:    {pid}")
    if tail:
        click.echo("  Recent logs:")
        for line in tail.splitlines():
            click.echo(f"    {line}")


# ---------------------------------------------------------------------------
# serve (MCP server)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# cost estimation
# ---------------------------------------------------------------------------


@cli.command()
@click.argument("file_path", type=click.Path(exists=True))
@click.option(
    "--material",
    "-m",
    default=None,
    help="Filament material. Default: what the file was sliced for, else PLA.",
)
@click.option("--electricity-rate", default=USD_PER_KWH, type=float, help="USD per kWh.")
@click.option("--printer-wattage", default=PRINTER_WATTS, type=float, help="Printer watts.")
@click.option(
    "--plate", "plate_number", default=None, type=click.IntRange(min=1),
    help="For a sliced 3MF of several plates, the plate to price. Default: every plate together.",
)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def cost(
    file_path: str,
    material: str | None,
    electricity_rate: float,
    printer_wattage: float,
    plate_number: int | None,
    json_mode: bool,
) -> None:
    """Estimate print cost from a G-code file."""
    import json as _json

    from kiln.cost_estimator import CostEstimator

    try:
        estimator = CostEstimator()
        estimate = estimator.estimate_from_file(
            file_path,
            material=material,
            electricity_rate=electricity_rate,
            printer_wattage=printer_wattage,
            plate_number=plate_number,
        )
        data = estimate.to_dict()
        from kiln._pro_cost_bridge import attach_cost_intelligence
        from kiln.learned_print_time import attach_learned_time

        attach_cost_intelligence(data, file_path, plate_number=plate_number)
        learned = attach_learned_time(data)

        if json_mode:
            click.echo(
                _json.dumps(
                    {
                        "status": "success",
                        "data": data,
                    },
                    indent=2,
                )
            )
        else:
            click.echo(f"File:       {estimate.file_name}")
            if estimate.covers:
                click.echo(f"Priced:     {estimate.covers}")
            click.echo(f"Material:   {estimate.material}")
            click.echo(f"Filament:   {estimate.filament_length_meters:.2f} m ({estimate.filament_weight_grams:.1f} g)")
            click.echo(f"Filament $: ${estimate.filament_cost_usd:.2f}")
            if estimate.estimated_time_seconds:
                hours = estimate.estimated_time_seconds / 3600
                click.echo(f"Est. time:  {hours:.1f} hours")
                if learned and learned["learned"]:
                    click.echo(f"Kiln:       {learned['said']}")
                click.echo(f"Elec. $:    ${estimate.electricity_cost_usd:.2f}")
            click.echo(f"Total $:    ${estimate.total_cost_usd:.2f}")
            answer = data.get("cost_intelligence")
            if isinstance(answer, dict) and answer.get("summary"):
                click.echo(f"Kiln:       {answer['summary']}")
            for w in estimate.warnings:
                click.echo(f"Warning:    {w}")
    except FileNotFoundError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except ValueError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


@cli.command("estimate-before-design")
@click.option("--width", "width_mm", type=float, default=0.0, help="Part width (X) in mm.")
@click.option("--depth", "depth_mm", type=float, default=0.0, help="Part depth (Y) in mm.")
@click.option("--height", "height_mm", type=float, default=0.0, help="Part height (Z) in mm.")
@click.option("--template", "template_id", default="", help='Design template ID (e.g. "phone_stand").')
@click.option("--template-overrides", default="", help='JSON template param overrides (e.g. \'{"phone_width": 85}\').')
@click.option("--materials", "-m", default="PLA", help='Comma-separated materials (e.g. "PLA,PLA").')
@click.option("--fractions", default="", help='Comma-separated volume fractions (e.g. "0.85,0.15").')
@click.option("--roles", default="", help='Comma-separated role labels (e.g. "body,accent").')
@click.option("--infill", type=float, default=-1.0, help="Infill percent (0-100). -1 = auto.")
@click.option("--layer-height", type=float, default=0.0, help="Layer height in mm. 0 = auto.")
@click.option("--nozzle", type=float, default=0.4, help="Nozzle diameter in mm.")
@click.option("--walls", type=int, default=3, help="Number of perimeter shells.")
@click.option("--printer", "printer_id", default="", help='Printer model ID (e.g. "bambu_a1").')
@click.option("--electricity-rate", type=float, default=USD_PER_KWH, help="USD per kWh.")
@click.option("--printer-wattage", type=float, default=PRINTER_WATTS, help="Printer power in watts.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def estimate_before_design_cmd(
    ctx: click.Context,
    width_mm: float,
    depth_mm: float,
    height_mm: float,
    template_id: str,
    template_overrides: str,
    materials: str,
    fractions: str,
    roles: str,
    infill: float,
    layer_height: float,
    nozzle: float,
    walls: int,
    printer_id: str,
    electricity_rate: float,
    printer_wattage: float,
    json_mode: bool,
) -> None:
    """Estimate print time, cost, and filament usage BEFORE generating a model.

    No file needed — works from dimensions or a template ID alone.

    Examples:

        kiln estimate-before-design --width 120 --depth 120 --height 15 --printer bambu_a1

        kiln estimate-before-design --template phone_stand --printer bambu_a1

        kiln estimate-before-design --width 90 --depth 90 --height 12 -m "PLA,PLA" --fractions "0.85,0.15" --printer bambu_a1
    """
    import json as _json

    from kiln.pre_estimate import estimate_from_dimensions, estimate_from_template

    try:
        mat_list = [m.strip() for m in materials.split(",") if m.strip()]
        if not mat_list:
            mat_list = ["PLA"]

        frac_list: list[float] | None = None
        if fractions.strip():
            frac_list = [float(f.strip()) for f in fractions.split(",")]

        role_list: list[str] | None = None
        if roles.strip():
            role_list = [r.strip() for r in roles.split(",")]

        eff_infill: float | None = None if infill < 0 else infill
        eff_layer: float | None = layer_height if layer_height > 0 else None
        eff_printer: str | None = printer_id if printer_id else None

        tpl_overrides: dict | None = None
        if template_overrides.strip():
            tpl_overrides = _json.loads(template_overrides)

        if template_id.strip():
            est = estimate_from_template(
                template_id.strip(),
                param_overrides=tpl_overrides,
                materials=mat_list,
                material_fractions=frac_list,
                material_roles=role_list,
                infill_percent=eff_infill,
                layer_height_mm=eff_layer,
                nozzle_mm=nozzle,
                wall_layers=walls,
                printer_id=eff_printer,
                electricity_rate=electricity_rate,
                printer_wattage=printer_wattage,
            )
        else:
            if width_mm <= 0 or depth_mm <= 0 or height_mm <= 0:
                raise click.UsageError(
                    "Provide --width/--depth/--height or --template."
                )
            est = estimate_from_dimensions(
                width_mm,
                depth_mm,
                height_mm,
                materials=mat_list,
                material_fractions=frac_list,
                material_roles=role_list,
                infill_percent=eff_infill,
                layer_height_mm=eff_layer,
                nozzle_mm=nozzle,
                wall_layers=walls,
                printer_id=eff_printer,
                electricity_rate=electricity_rate,
                printer_wattage=printer_wattage,
            )

        if json_mode:
            click.echo(_json.dumps({"status": "success", "data": est.to_dict()}, indent=2))
        else:
            click.echo("\n  Pre-Design Estimate")
            click.echo(f"  Dimensions: {est.width_mm} × {est.depth_mm} × {est.height_mm} mm")
            click.echo(f"  Volume: ~{est.volume_mm3:.0f} mm³")
            click.echo(f"  Time: {est.estimated_time_human}")
            if est.tool_changes > 0:
                tc_time = est.tool_change_time_seconds
                tc_h, tc_rem = divmod(tc_time, 3600)
                tc_m = tc_rem // 60
                tc_str = f"{tc_h}h {tc_m}m" if tc_h else f"{tc_m}m"
                click.echo(
                    f"  Tool swaps: {est.tool_changes} ({est.tool_change_type}, +{tc_str})"
                )
            click.echo("\n  Filament:")
            for f in est.filaments:
                click.echo(
                    f"    {f.material} ({f.role}): {f.weight_grams}g, "
                    f"{f.length_meters}m — ${f.cost_usd:.2f}"
                )
            click.echo("\n  Cost:")
            click.echo(f"    Filament: ${est.filament_cost_usd:.2f}")
            click.echo(f"    Electricity: ${est.electricity_cost_usd:.2f}")
            click.echo(f"    Total: ${est.total_cost_usd:.2f}")
            click.echo(f"\n  Settings: {est.infill_percent:.0f}% infill, {est.layer_height_mm}mm layers, {est.nozzle_mm}mm nozzle")
            if est.printer_id:
                click.echo(f"  Printer: {est.printer_id}")
            click.echo(f"  Confidence: {est.confidence}")
            for note in est.confidence_notes:
                click.echo(f"    - {note}")
            for warn in est.warnings:
                click.echo(f"  ⚠ {warn}")
            click.echo()

    except click.UsageError:
        raise
    except ValueError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


@cli.command("compare-cost")
@click.argument("file_path", type=click.Path(exists=True))
@click.option(
    "--material",
    "-m",
    default=None,
    help="Filament material for the local estimate. Default: what the file was sliced for, else PLA.",
)
@click.option("--fulfillment-material", default=None, help="Material ID for fulfillment quote.")
@click.option("--quantity", "-q", default=1, type=int, help="Quantity for fulfillment.")
@click.option("--electricity-rate", default=USD_PER_KWH, type=float, help="USD per kWh.")
@click.option("--printer-wattage", default=PRINTER_WATTS, type=float, help="Printer watts.")
@click.option("--country", default="", help="Country the mailed print ships to, as its two-letter code (US, DE).")
@click.option(
    "--provider",
    default=None,
    type=click.Choice(["craftcloud", "proxy"]),
    help="Fulfillment provider (default: auto-detect, falls back to craftcloud).",
)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def compare_cost(
    file_path: str,
    material: str | None,
    fulfillment_material: str | None,
    quantity: int,
    electricity_rate: float,
    printer_wattage: float,
    country: str,
    provider: str | None,
    json_mode: bool,
) -> None:
    """Compare local printing cost vs. outsourced manufacturing.

    The mailed price depends on the country it ships to: with
    --fulfillment-material and no --country, Kiln asks which one.
    """
    import json as _json

    from kiln.cost_estimator import CostEstimator
    from kiln.fulfillment_service import COUNTRY_NEEDED, COUNTRY_NEEDED_CODE

    if fulfillment_material:
        country = _country_or_ask(country, json_mode=json_mode)
    mailed = bool(fulfillment_material) and bool(country)
    result: dict = {}

    # Local estimate
    try:
        estimator = CostEstimator()
        estimate = estimator.estimate_from_file(
            file_path,
            material=material,
            electricity_rate=electricity_rate,
            printer_wattage=printer_wattage,
        )
        local = estimate.to_dict()
        from kiln._pro_cost_bridge import attach_cost_intelligence
        from kiln.learned_print_time import attach_learned_time

        attach_cost_intelligence(local, file_path)
        attach_learned_time(local)
        result["local"] = {"available": True, "estimate": local}
    except ValueError as exc:
        result["local"] = {"available": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
    except Exception as exc:
        result["local"] = {"available": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

    # Fulfillment quote (optional): the order service kiln-pro installs, else
    # the one that quotes through Kiln's servers.
    from kiln.arrival import size_not_chosen

    size_refusal = size_not_chosen(file_path) if mailed else None
    service = _order_service_or_served() if mailed and size_refusal is None else None
    if fulfillment_material and not mailed:
        result["fulfillment"] = {"available": False, "error": COUNTRY_NEEDED, "code": COUNTRY_NEEDED_CODE}
    elif size_refusal is not None:
        result["fulfillment"] = {
            "available": False,
            "error": size_refusal["message"],
            **{k: size_refusal[k] for k in ("code", "extents", "next_call") if k in size_refusal},
        }
    elif fulfillment_material:
        from kiln.fulfillment_service import file_to_price

        # A model that arrived lying down is priced standing up, from a
        # turned copy; the file named is never rewritten.
        priced = file_to_price(file_path)
        try:
            QR = service.QuoteRequest
            get_provider = service.get_provider

            # Use explicit provider, or auto-detect, or fall back to
            # craftcloud (which works without any API key for quotes).
            fulfillment_provider = None
            try:
                fulfillment_provider = get_provider(provider)
            except Exception:
                # Proxy unreachable or no env vars — fall back to Craftcloud direct
                if provider is None:
                    fulfillment_provider = get_provider("craftcloud")
                else:
                    raise

            # Resolve simple material names (PLA, Nylon, etc.) to provider IDs
            resolved_material = fulfillment_material
            if len(fulfillment_material) < 20 or "-" not in fulfillment_material:
                # Looks like a simple name, not a UUID — resolve it
                try:
                    resolved_material = _resolve_fulfillment_material(
                        service, fulfillment_material, provider_name=provider
                    )
                    if not json_mode:
                        click.echo(f"  Resolved material {fulfillment_material!r} → {resolved_material}")
                except click.ClickException:
                    # Fall through with the original name; provider may accept it
                    pass

            # Get quote, falling back to Craftcloud if provider fails
            def _get_quote_with_fallback() -> Any:
                try:
                    return fulfillment_provider.get_quote(
                        QR(
                            file_path=priced.path,
                            material_id=resolved_material,
                            quantity=quantity,
                            shipping_country=country,
                        )
                    )
                except Exception:
                    if provider is None and fulfillment_provider.name != "craftcloud":
                        if not json_mode:
                            click.echo(f"  {fulfillment_provider.name} unavailable, falling back to craftcloud...")
                        cc = get_provider("craftcloud")
                        return cc.get_quote(
                            QR(
                                file_path=priced.path,
                                material_id=resolved_material,
                                quantity=quantity,
                                shipping_country=country,
                            )
                        )
                    raise

            quote = _get_quote_with_fallback()
            result["fulfillment"] = {"available": True, "shipping_country": country, "quote": quote.to_dict()}
            if priced.pose:
                result["fulfillment"]["pose"] = priced.block()
        except FulfillmentError as exc:
            result["fulfillment"] = {"available": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
        except Exception as exc:
            result["fulfillment"] = {"available": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
    else:
        result["fulfillment"] = {"available": False, "error": "No --fulfillment-material specified"}

    if json_mode:
        click.echo(_json.dumps({"status": "success", "data": result}, indent=2))
    else:
        click.echo("=== Local Printing ===")
        if result["local"]["available"]:
            est = result["local"]["estimate"]
            click.echo(f"  Material:   {est['material']}")
            click.echo(f"  Filament:   {est['filament_weight_grams']:.1f} g")
            click.echo(f"  Total:      ${est['total_cost_usd']:.2f}")
            if est.get("estimated_time_seconds"):
                click.echo(f"  Time:       {est['estimated_time_seconds'] / 3600:.1f} hours")
                if (est.get("learned_time") or {}).get("learned"):
                    click.echo(f"  Kiln:       {est['learned_time']['said']}")
        else:
            click.echo(f"  Error: {result['local'].get('error', 'unavailable')}")

        click.echo()
        click.echo("=== Outsourced Manufacturing ===")
        if result["fulfillment"]["available"]:
            q = result["fulfillment"]["quote"]
            if said := (result["fulfillment"].get("pose") or {}).get("said"):
                click.echo(f"  {said}")
            click.echo(f"  Material:   {q['material']}")
            click.echo(f"  Ships to:   {country}")
            click.echo(f"  Unit price: ${q['unit_price']:.2f}")
            click.echo(f"  Total:      ${q['total_price']:.2f}")
            if q.get("lead_time_days"):
                click.echo(f"  Lead time:  {q['lead_time_days']} days")
            for so in q.get("shipping_options", []):
                click.echo(f"  Shipping:   {so['name']} — ${so['price']:.2f} ({so.get('estimated_days', '?')} days)")
        else:
            click.echo(f"  {result['fulfillment'].get('error', 'unavailable')}")


# ---------------------------------------------------------------------------
# Fulfillment material lookup
# ---------------------------------------------------------------------------

# Common material name aliases → search terms for the Craftcloud catalog
_MATERIAL_ALIASES: dict[str, list[str]] = {
    "pla": ["PLA"],
    "petg": ["PETG"],
    "abs": ["ABS"],
    "tpu": ["TPU"],
    "asa": ["ASA"],
    "nylon": ["Nylon", "PA12", "PA11"],
    "pa12": ["PA12", "Nylon"],
    "pa11": ["PA11", "Nylon"],
    "resin": ["Resin", "SLA"],
    "metal": ["Steel", "Aluminum", "Titanium"],
    "steel": ["Steel", "Stainless"],
    "aluminum": ["Aluminum"],
    "titanium": ["Titanium"],
    "copper": ["Copper"],
    "carbon": ["Carbon"],
    "wood": ["Wood"],
    "flex": ["Flex", "TPU"],
}


def _resolve_fulfillment_material(
    service: Any,
    simple_name: str,
    provider_name: str | None = None,
) -> str:
    """Resolve a simple material name (PLA, PETG, etc.) to a provider material ID.

    Fetches the provider's material catalog, searches for matches by name,
    and returns the best matching material config ID.

    :param service: The order service (:func:`kiln.fulfillment_service.order_service`).
    :param simple_name: Simple material name like "PLA", "Nylon", etc.
    :param provider_name: Fulfillment provider name (default: auto-detect).
    :returns: The material config ID string (e.g., a UUID for Craftcloud).
    :raises click.ClickException: If no matching material is found.
    """
    get_provider = service.get_provider

    try:
        prov = get_provider(provider_name)
    except Exception:
        if provider_name is None:
            prov = get_provider("craftcloud")
        else:
            raise

    try:
        materials = prov.list_materials()
    except Exception:
        if provider_name is None and prov.name != "craftcloud":
            prov = get_provider("craftcloud")
            materials = prov.list_materials()
        else:
            raise

    if not materials:
        raise click.ClickException("No materials available from the fulfillment provider.")

    import re as _re

    query = simple_name.strip().lower()
    search_terms = _MATERIAL_ALIASES.get(query, [simple_name])

    # Score each material by how well it matches (word-boundary matching)
    scored: list[tuple[int, Any]] = []
    for mat in materials:
        name_lower = mat.name.lower()
        tech_lower = mat.technology.lower()
        score = 0
        for term in search_terms:
            term_l = term.lower()
            pattern = r"(?<![a-z])" + _re.escape(term_l) + r"(?![a-z])"
            if _re.search(pattern, name_lower):
                score += 10
            if _re.search(pattern, tech_lower):
                score += 3
        # Bonus for "Standard" finish (most common)
        if "standard" in mat.finish.lower():
            score += 2
        # Bonus for FDM technology (matches PLA/PETG/ABS expectations)
        if query in ("pla", "petg", "abs", "tpu", "asa") and "fdm" in tech_lower:
            score += 5
        if score > 0:
            scored.append((score, mat))

    if not scored:
        # If the name looks like a UUID already, pass it through
        if len(simple_name) > 20 and "-" in simple_name:
            return simple_name
        raise click.ClickException(
            f"No matching material found for {simple_name!r}. "
            f"Run 'kiln fulfillment-materials' to see available materials."
        )

    scored.sort(key=lambda x: x[0], reverse=True)
    best = scored[0][1]
    return best.id


@cli.command("fulfillment-materials")
@click.option("--search", "-s", default=None, help="Search/filter materials by name (e.g. PLA, Nylon, Resin).")
@click.option(
    "--provider",
    default=None,
    type=click.Choice(["craftcloud", "proxy"]),
    help="Fulfillment provider (default: auto-detect).",
)
@click.option("--technology", "-t", default=None, help="Filter by technology (FDM, SLA, SLS, MJF, etc.).")
@click.option("--limit", "-n", default=25, type=int, help="Max materials to show (default 25).")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def fulfillment_materials(
    search: str | None,
    provider: str | None,
    technology: str | None,
    limit: int,
    json_mode: bool,
) -> None:
    """List available materials from fulfillment providers.

    Shows material IDs, names, technologies, colors, and finishes.
    Use --search to find specific materials (e.g. PLA, Nylon, Resin).
    Use the material ID with compare-cost --fulfillment-material.

    \b
    Examples:
        kiln fulfillment-materials
        kiln fulfillment-materials --search PLA
        kiln fulfillment-materials --technology SLS --limit 50
        kiln fulfillment-materials --search Nylon --json
    """
    import json

    service = _require_order_service(json_mode)
    get_provider = service.get_provider
    FulfillmentError = service.FulfillmentError

    try:
        try:
            prov = get_provider(provider)
        except Exception:
            if provider is None:
                prov = get_provider("craftcloud")
            else:
                raise

        if not json_mode:
            click.echo(f"Fetching materials from {prov.name}...")

        try:
            materials = prov.list_materials()
        except Exception:
            # If auto-detected provider fails (e.g., proxy unreachable),
            # fall back to Craftcloud which works without API key.
            if provider is None and prov.name != "craftcloud":
                if not json_mode:
                    click.echo(f"  {prov.name} unavailable, falling back to craftcloud...")
                prov = get_provider("craftcloud")
                materials = prov.list_materials()
            else:
                raise

        if not materials:
            click.echo(format_error("No materials returned by provider.", json_mode=json_mode))
            return

        # Filter by search term (word-boundary matching to avoid
        # false positives like "PLA" matching "electroplated")
        if search:
            import re as _re

            query = search.strip().lower()
            search_terms = _MATERIAL_ALIASES.get(query, [search])
            filtered = []
            for mat in materials:
                text = f"{mat.name} {mat.technology} {mat.color} {mat.finish}".lower()
                for term in search_terms:
                    # Word boundary match: PLA must not be part of a larger word
                    if _re.search(r"(?<![a-z])" + _re.escape(term.lower()) + r"(?![a-z])", text):
                        filtered.append(mat)
                        break
            materials = filtered

        # Filter by technology (check both the technology field and material name,
        # since some providers like Craftcloud use "3d_printing" as technology
        # and embed the actual tech (SLS, FDM, SLA, etc.) in the name)
        if technology:
            import re as _re2

            tech_q = technology.strip().lower()
            tech_pattern = r"(?<![a-z])" + _re2.escape(tech_q) + r"(?![a-z])"
            materials = [
                m
                for m in materials
                if m.technology.lower() == tech_q
                or _re2.search(tech_pattern, m.name.lower())
                or _re2.search(tech_pattern, m.technology.lower())
            ]

        total_count = len(materials)
        materials = materials[:limit]

        if json_mode:
            click.echo(
                json.dumps(
                    {
                        "status": "success",
                        "data": {
                            "provider": prov.name,
                            "total_count": total_count,
                            "shown": len(materials),
                            "materials": [m.to_dict() for m in materials],
                        },
                    },
                    indent=2,
                )
            )
        else:
            click.echo(f"\nFound {total_count} materials" + (f" (showing first {limit})" if total_count > limit else ""))
            click.echo(f"{'ID':<40} {'Technology':<8} {'Name':<50} {'Color':<12} {'Finish'}")
            click.echo("─" * 130)
            for mat in materials:
                name_display = mat.name[:48] + ".." if len(mat.name) > 50 else mat.name
                click.echo(
                    f"{mat.id:<40} {mat.technology:<8} {name_display:<50} {mat.color:<12} {mat.finish}"
                )
            if total_count > limit:
                click.echo(f"\n… {total_count - limit} more. Use --limit {total_count} to see all.")
            click.echo("\nUse material ID with: kiln compare-cost model.stl --fulfillment-material <ID>")

    except FulfillmentError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


# ---------------------------------------------------------------------------
# material tracking
# ---------------------------------------------------------------------------


@cli.group()
def material() -> None:
    """Manage loaded filament materials and spool inventory."""


@material.command("set")
@click.option("--type", "-t", "material_type", required=True, help="Material type (PLA, PETG, etc.).")
@click.option("--color", "-c", default=None, help="Filament color.")
@click.option("--spool", default=None, help="Spool ID to link.")
@click.option("--tool", default=0, type=int, help="Tool/extruder index.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def material_set(
    ctx: click.Context,
    material_type: str,
    color: str | None,
    spool: str | None,
    tool: int,
    json_mode: bool,
) -> None:
    """Record which material is loaded in the printer."""
    import json as _json

    from kiln.materials import MaterialTracker
    from kiln.persistence import get_db

    try:
        printer_name = ctx.obj.get("printer") or "default"
        tracker = MaterialTracker(db=get_db())
        mat = tracker.set_material(
            printer_name=printer_name,
            material_type=material_type,
            color=color,
            spool_id=spool,
            tool_index=tool,
            # Stated at the writer: this is the operator typing a material
            # name, so readers must not report it back as a sensor reading.
            determined_by="user_reported",
        )
        if json_mode:
            click.echo(
                _json.dumps(
                    {
                        "status": "success",
                        "data": mat.to_dict(),
                    },
                    indent=2,
                )
            )
        else:
            click.echo(f"Set {printer_name} tool {tool}: {mat.material_type}" + (f" ({color})" if color else ""))
    except OSError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


@material.command("show")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.option("--live", is_flag=True, default=False, help="Query printer directly (AMS/filament sensor).")
@click.pass_context
def material_show(ctx: click.Context, json_mode: bool, live: bool) -> None:
    """Show loaded materials for the active printer.

    By default queries the local material database.  Use --live to query
    the printer directly (e.g. Bambu AMS slot data via MQTT).  When the
    local database is empty, --live is tried automatically as a fallback.
    """
    import json as _json

    from kiln.materials import MaterialTracker
    from kiln.persistence import get_db

    try:
        printer_name = ctx.obj.get("printer") or "default"

        # --live: skip local DB, go straight to printer.
        if not live:
            tracker = MaterialTracker(db=get_db())
            materials = tracker.get_all_materials(printer_name)
            if materials:
                if json_mode:
                    click.echo(
                        _json.dumps(
                            {"status": "success", "source": "database",
                             "data": [m.to_dict() for m in materials]},
                            indent=2,
                        )
                    )
                else:
                    for m in materials:
                        line = f"Tool {m.tool_index}: {m.material_type}"
                        if m.color:
                            line += f" ({m.color})"
                        if m.remaining_grams is not None:
                            line += f" — {m.remaining_grams:.0f}g remaining"
                        click.echo(line)
                    # These rows are a record of what someone typed, not a
                    # reading, so they are printed with where they came from.
                    if not all(m.is_sensed for m in materials):
                        click.echo(
                            "Recorded with `kiln material set` — no sensor "
                            "confirmed this. Use --live to ask the printer."
                        )
                return
            # Local DB empty — fall through to live query.

        # Live query: ask the printer what's loaded.
        import time as _time

        try:
            adapter = _get_adapter_from_ctx(ctx)
        except (click.ClickException, Exception):
            if not live:
                # Not live: say nothing is loaded.
                if json_mode:
                    click.echo(_json.dumps({"status": "success", "source": "database", "data": []}, indent=2))
                else:
                    click.echo("No materials loaded. Use --live to query printer directly.")
                return
            raise

        ams_data = None
        if hasattr(adapter, "get_ams_status"):
            # After connecting, poll for AMS tray data until it appears or
            # the wait ends.
            if not json_mode:
                click.echo("Querying printer for AMS data...")
            with contextlib.suppress(Exception):
                adapter.get_state()  # Triggers MQTT connect + pushall.
            for _attempt in range(5):
                _time.sleep(2.0)
                ams_data = adapter.get_ams_status()
                if ams_data and ams_data.get("units"):
                    break
                # Ask for a full status again.
                if hasattr(adapter, "_publish_command") and hasattr(adapter, "_next_seq"):
                    with contextlib.suppress(Exception):
                        adapter._publish_command(
                            {"pushing": {"sequence_id": adapter._next_seq(), "command": "pushall"}}
                        )

        if ams_data and ams_data.get("units"):
            from kiln.bambu_trays import read_tray_id, reading_slots

            # The report's ``feeding`` record is the printer's own tray id;
            # each tray carries its unit's slot, so the feeding tray is found
            # by computing the same id from unit and slot.
            record = ams_data.get("feeding") if "feeding" in ams_data else None
            feeding = (
                read_tray_id(record.get("tray_id"), reading=ams_data) if isinstance(record, dict)
                else None if "feeding" in ams_data
                else read_tray_id(ams_data.get("tray_now"), reading=ams_data)
            )
            placed = {(found.unit, found.slot): found for found in reading_slots(ams_data)}
            slots: list[dict] = []
            for position, unit in enumerate(ams_data["units"]):
                unit_id = int(unit.get("unit_id", position))
                humidity = unit.get("humidity")
                # The adapter flags humidity / remaining unknown on hardware
                # that can't measure them (AMS Lite, untagged spools); drop
                # the value rather than show a placeholder as a real reading.
                humidity_known = bool(unit.get("humidity_known"))
                for tray in unit.get("trays", []):
                    try:
                        found = placed[(unit_id, int(tray.get("slot", 0)))]
                    except (TypeError, ValueError, KeyError):
                        continue
                    tid, name = found.tray_id, found.name
                    color_hex = tray.get("tray_color", "")
                    # Convert RRGGBBAA hex to readable color name or short hex.
                    color_display = f"#{color_hex[:6]}" if len(color_hex) >= 6 else color_hex
                    tray_type = tray.get("tray_type", "")
                    remain = tray.get("remain")
                    remaining_known = tray.get("remaining_known")
                    is_active = feeding is not None and feeding.tray_id == tid
                    entry = {
                        # Studio's name for the slot and the printer's id for
                        # the tray (what start_print's ams_mapping takes).
                        "slot": name,
                        "tray_id": tid,
                        "type": tray_type,
                        "color": color_display,
                        "color_raw": color_hex,
                        "remain_pct": (
                            remain
                            if remaining_known and isinstance(remain, (int, float))
                            else None
                        ),
                        "active": is_active,
                        "nozzle_temp_min": tray.get("nozzle_temp_min"),
                        "nozzle_temp_max": tray.get("nozzle_temp_max"),
                        "bed_temp": tray.get("bed_temp"),
                    }
                    if humidity is not None and humidity_known:
                        entry["humidity_pct"] = humidity
                    slots.append(entry)

            if json_mode:
                click.echo(_json.dumps({"status": "success", "source": "printer", "data": slots}, indent=2))
            else:
                click.echo("AMS slots (live from printer):")
                for s in slots:
                    active = " ◀ active" if s["active"] else ""
                    remain = f" — {s['remain_pct']}% left" if s.get("remain_pct") is not None else ""
                    ttype = s["type"] or "empty"
                    color = f" ({s['color']})" if s["color"] else ""
                    click.echo(f"  Slot {s['slot']}: {ttype}{color}{remain}{active}")
        else:
            # No AMS — try filament sensor.
            filament = None
            if hasattr(adapter, "get_filament_status"):
                filament = adapter.get_filament_status()
            if filament:
                if json_mode:
                    click.echo(_json.dumps({"status": "success", "source": "printer", "data": filament}, indent=2))
                else:
                    detected = filament.get("detected", "unknown")
                    click.echo(f"Filament sensor: {'detected' if detected else 'not detected'}")
            else:
                if json_mode:
                    click.echo(_json.dumps({"status": "success", "source": "printer", "data": []}, indent=2))
                else:
                    click.echo("No AMS or filament data available from printer.")
    except click.ClickException:
        raise
    except OSError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


def _spool_tracking_lines(tracking: dict[str, Any]) -> list[str]:
    """The terminal's lines for what :func:`kiln.material_inventory.spool_tracking`
    added: when each spool runs out, what each part cost, and its note."""
    answer = tracking.get("spool_tracking")
    if not isinstance(answer, dict):
        note = tracking.get("spool_tracking_note")
        return ["", str(note)] if note else []
    lines = [""]
    for spool in answer.get("spools") or []:
        days_left = spool.get("days_until_empty")
        if isinstance(days_left, (int, float)):
            lines.append(f"{str(spool.get('spool_id') or '')[:8]}  runs out in about {days_left:g} days")
    for row in answer.get("part_costs") or []:
        each = row.get("cost_per_part_usd")
        if isinstance(each, (int, float)):
            lines.append(f"{row.get('printer_name')} {row.get('material_type') or ''}: "
                         f"{row.get('parts')} parts, about ${each:.2f} of plastic each")
    if answer.get("note"):
        lines.append(str(answer["note"]))
    return lines


@material.command("spools")
@click.option("--days", default=30, type=click.IntRange(1, 3650),
              help="Days of prints that set each spool's pace and the part costs (default 30).")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def material_spools(days: int, json_mode: bool) -> None:
    """List all tracked filament spools.

    Signed in with one printer, or on Kiln Business with several, the list
    also says when each spool will run out and what each part cost in
    plastic (the same answer as the ``list_spools`` tool).
    """
    import json as _json

    from kiln.material_inventory import spool_tracking
    from kiln.materials import MaterialTracker
    from kiln.persistence import get_db

    try:
        tracker = MaterialTracker(db=get_db())
        spools = tracker.list_spools()
        tracking: dict[str, Any] = {}
        if spools:
            try:
                tracking = spool_tracking(get_db(), days=days, tool="material_spools", src="cli")
            except Exception:  # noqa: BLE001 -- the spools are listed whatever the tracking does
                tracking = {}
        if json_mode:
            click.echo(
                _json.dumps(
                    {
                        "status": "success",
                        "data": [s.to_dict() for s in spools],
                        **tracking,
                    },
                    indent=2,
                )
            )
        else:
            if not spools:
                click.echo("No spools tracked.")
            for s in spools:
                line = f"{s.id[:8]}  {s.material_type}"
                if s.color:
                    line += f" ({s.color})"
                if s.brand:
                    line += f" — {s.brand}"
                line += f" — {s.remaining_grams:.0f}/{s.weight_grams:.0f}g"
                click.echo(line)
            for line in _spool_tracking_lines(tracking):
                click.echo(line)
    except OSError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


@material.command("add-spool")
@click.option("--type", "-t", "material_type", required=True, help="Material type.")
@click.option("--color", "-c", default=None, help="Color.")
@click.option("--brand", "-b", default=None, help="Brand.")
@click.option("--weight", default=1000.0, type=float, help="Total weight in grams.")
@click.option("--cost", default=None, type=float, help="Cost in USD.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def material_add_spool(
    material_type: str,
    color: str | None,
    brand: str | None,
    weight: float,
    cost: float | None,
    json_mode: bool,
) -> None:
    """Add a new filament spool to inventory."""
    import json as _json

    from kiln.materials import MaterialTracker
    from kiln.persistence import get_db

    try:
        tracker = MaterialTracker(db=get_db())
        spool = tracker.add_spool(
            material_type=material_type,
            color=color,
            brand=brand,
            weight_grams=weight,
            cost_usd=cost,
        )
        if json_mode:
            click.echo(
                _json.dumps(
                    {
                        "status": "success",
                        "data": spool.to_dict(),
                    },
                    indent=2,
                )
            )
        else:
            click.echo(f"Added spool {spool.id}: {spool.material_type} {spool.weight_grams:.0f}g")
    except OSError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


# ---------------------------------------------------------------------------
# bed leveling
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--trigger", is_flag=True, help="Trigger bed leveling now.")
@click.option("--status", "show_status", is_flag=True, default=True, help="Show leveling status.")
@click.option("--set-prints", default=None, type=int, help="Set max prints between levels.")
@click.option("--set-hours", default=None, type=float, help="Set max hours between levels.")
@click.option("--enable/--disable", default=None, help="Enable/disable auto-leveling.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def level(
    ctx: click.Context,
    trigger: bool,
    show_status: bool,
    set_prints: int | None,
    set_hours: float | None,
    enable: bool | None,
    json_mode: bool,
) -> None:
    """Manage bed leveling triggers and status."""
    import json as _json

    from kiln.bed_leveling import BedLevelManager
    from kiln.persistence import get_db

    try:
        printer_name = ctx.obj.get("printer") or "default"
        mgr = BedLevelManager(db=get_db())

        # Update policy if options given
        if set_prints is not None or set_hours is not None or enable is not None:
            policy = mgr.get_policy(printer_name)
            if set_prints is not None:
                policy.max_prints_between_levels = set_prints
            if set_hours is not None:
                policy.max_hours_between_levels = set_hours
            if enable is not None:
                policy.enabled = enable
            mgr.set_policy(printer_name, policy)
            click.echo(f"Updated leveling policy for {printer_name}")

        if trigger:
            adapter = _get_adapter_from_ctx(ctx)
            result = mgr.trigger_level(
                printer_name, adapter, printer_id=_saved_printer_model(ctx.obj.get("printer")),
            )
            from kiln.level_bed import exit_code

            code = exit_code(result)
            if json_mode:
                status = {0: "success", 2: "unconfirmed"}.get(code, "error")
                click.echo(_json.dumps({"status": status, "data": result}, indent=2))
            else:
                click.echo(result["message"])
            if code:
                sys.exit(code)
            return

        status = mgr.check_needed(printer_name)
        if json_mode:
            click.echo(
                _json.dumps(
                    {
                        "status": "success",
                        "data": status.to_dict(),
                    },
                    indent=2,
                )
            )
        else:
            click.echo(f"Printer:        {status.printer_name}")
            click.echo(f"Needs leveling: {'Yes' if status.needs_leveling else 'No'}")
            if status.trigger_reason:
                click.echo(f"Reason:         {status.trigger_reason}")
            click.echo(f"Prints since:   {status.prints_since_level}")
            if status.last_leveled_at:
                import time

                age = (time.time() - status.last_leveled_at) / 3600
                click.echo(f"Last leveled:   {age:.1f} hours ago")
    except click.ClickException:
        raise
    except PrinterError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


# ---------------------------------------------------------------------------
# webcam streaming
# ---------------------------------------------------------------------------


def _stream_check_nearby(adapter: Any, printer_name: str | None, nearby: dict[str, Any], *, said: bool) -> None:
    """Show what the camera check found beside the printer; at a terminal, ask about each and keep on a yes."""
    from kiln import camera_find
    from kiln.cli_command import kiln_command

    if said:
        click.echo("")
    click.echo(nearby["summary"])
    fresh = [row for row in nearby["found"] if not row.get("saved_for")]
    if not fresh:
        if nearby["next_step"]:
            click.echo(f"Next step: {nearby['next_step']}")
        return
    addon = nearby.get("camera_addon")
    if isinstance(addon, dict) and addon.get("message"):
        click.echo(addon["message"])
    for row in fresh:
        if row.get("picture"):
            click.echo(f"  {row['address']}: a picture from it is saved at {row['picture']}")
        else:
            click.echo(f"  {row['address']}: Kiln could not save a picture from it.")
    if not _sharing_confirmable():
        click.echo(
            f"Look at each picture, then run `{kiln_command('stream --check')}` at a terminal "
            "to keep the one that shows this printer's plate."
        )
        return
    for row in fresh:
        if not row.get("picture"):
            continue
        if not click.confirm(f"Open {row['picture']}. Does it show this printer's plate?", default=False):
            continue
        try:
            kept = camera_find.keep_for(adapter, printer_name, row["address"], by=camera_find.BY_PERSON)
        except camera_find.NotKept as exc:
            click.echo(str(exc))
            continue
        click.echo(f"Saved as {kept['printer']}'s camera. `{kiln_command('snapshot')}` now shows its picture.")
        return
    click.echo("Kiln saved nothing.")


@cli.command("stream")
@click.option("--port", default=8081, type=int, help="Local port for stream server.")
@click.option("--stop", "do_stop", is_flag=True, help="Stop active stream.")
@click.option(
    "--check",
    "do_check",
    is_flag=True,
    help="Check what this printer's likely camera addresses serve. Reads only; registers nothing.",
)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def stream(ctx: click.Context, port: int, do_stop: bool, do_check: bool, json_mode: bool) -> None:
    """Start or stop the MJPEG webcam streaming proxy, or check the printer's camera."""
    import json as _json

    from kiln.streaming import MJPEGProxy

    proxy = MJPEGProxy()

    try:
        if do_check:
            if do_stop:
                click.echo(format_error("Use --check or --stop, not both.", code="BAD_REQUEST", json_mode=json_mode))
                sys.exit(1)

            from kiln.camera_check import (
                NO_CAMERA_CHECK_MESSAGE,
                run_camera_checks,
                summarize_camera_checks,
            )
            from kiln.runtime_env import is_hosted_multitenant
            from kiln.streaming import LOCAL_ONLY_MESSAGE, has_camera_check

            # Refused before the printer is resolved, as the tool door does.
            if is_hosted_multitenant():
                click.echo(format_error(LOCAL_ONLY_MESSAGE, code="LOCAL_ONLY", json_mode=json_mode))
                sys.exit(1)

            adapter = _get_adapter_from_ctx(ctx)
            from kiln import camera_find, plate_state

            nearby = None
            if plate_state.camera_of(adapter) != "printer":
                with _camera_seen_through():
                    nearby = camera_find.look_beside(adapter, ctx.obj.get("printer"), door="cli")
            if not has_camera_check(adapter) and nearby is None:
                click.echo(format_error(NO_CAMERA_CHECK_MESSAGE, code="NO_CAMERA_CHECK", json_mode=json_mode))
                sys.exit(1)
            checks: list[dict[str, Any]] = []
            summary, next_step = (nearby["summary"], nearby["next_step"]) if nearby else ("", None)
            if has_camera_check(adapter):
                results = run_camera_checks(adapter, printer_name=ctx.obj.get("printer"))
                summary, next_step = summarize_camera_checks(results, adapter, door="cli")
                checks = [result.to_dict() for result in results]
            if json_mode:
                data = {"checks": checks, "summary": summary, "next_step": next_step}
                if nearby is not None:
                    data["nearby"] = nearby
                click.echo(_json.dumps({"status": "success", "data": data}, indent=2))
                return
            for check in checks:
                click.echo(f"{check['probe_id']}: {check['result']}  {check['url']}")
                click.echo(f"  {check['detail']}")
                click.echo(f"  Where this address comes from: {check['basis']}")
            if checks or nearby is None:
                click.echo(summary)
                if next_step:
                    click.echo(f"Next step: {next_step}")
            if nearby is not None:
                _stream_check_nearby(adapter, ctx.obj.get("printer"), nearby, said=bool(checks))
            return

        if do_stop:
            info = proxy.stop()
            if json_mode:
                click.echo(_json.dumps({"status": "success", "data": info.to_dict()}, indent=2))
            else:
                click.echo("Stream stopped.")
            return

        from kiln.runtime_env import is_hosted_multitenant
        from kiln.streaming import LOCAL_ONLY_MESSAGE, plan_relay

        if is_hosted_multitenant():
            click.echo(format_error(LOCAL_ONLY_MESSAGE, code="LOCAL_ONLY", json_mode=json_mode))
            sys.exit(1)

        adapter = _get_adapter_from_ctx(ctx)
        plan = plan_relay(adapter, printer_name=ctx.obj.get("printer"))
        if plan.source is None:
            click.echo(
                format_error(
                    plan.message or "Webcam streaming not available for this printer.",
                    code=plan.code or "NO_STREAM",
                    json_mode=json_mode,
                )
            )
            sys.exit(1)

        printer_name = ctx.obj.get("printer") or "default"
        info = proxy.start(frame_source=plan.source, port=port, printer_name=printer_name)
        if json_mode:
            click.echo(_json.dumps({"status": "success", "data": info.to_dict()}, indent=2))
        else:
            click.echo(f"Stream started at {info.local_url}")
            click.echo("Press Ctrl+C to stop.")
            import time

            try:
                while proxy.active:
                    time.sleep(1)
            except KeyboardInterrupt:
                proxy.stop()
                click.echo("\nStream stopped.")
    except click.ClickException:
        raise
    except PrinterError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


# ---------------------------------------------------------------------------
# plugins
# ---------------------------------------------------------------------------


@cli.group()
def plugins() -> None:
    """Plugin management."""


@plugins.command("list")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def plugins_list(json_mode: bool) -> None:
    """List all discovered plugins."""
    import json as _json

    from kiln.plugins import PluginManager

    mgr = PluginManager()
    discovered = mgr.discover()
    if json_mode:
        click.echo(
            _json.dumps(
                {
                    "status": "success",
                    "data": [p.to_dict() for p in discovered],
                },
                indent=2,
            )
        )
    else:
        if not discovered:
            click.echo("No plugins found.")
        for p in discovered:
            status = "active" if p.active else "inactive"
            if p.error:
                status = f"error: {p.error}"
            click.echo(f"{p.name} v{p.version} [{status}]")
            if p.description:
                click.echo(f"  {p.description}")


@plugins.command("info")
@click.argument("name")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def plugins_info(name: str, json_mode: bool) -> None:
    """Show details for a specific plugin."""
    import json as _json

    from kiln.plugins import PluginManager

    mgr = PluginManager()
    mgr.discover()
    info = mgr.get_plugin_info(name)
    if info is None:
        click.echo(format_error(f"Plugin {name!r} not found.", json_mode=json_mode))
        sys.exit(1)
    if json_mode:
        click.echo(_json.dumps({"status": "success", "data": info.to_dict()}, indent=2))
    else:
        click.echo(f"Name:    {info.name}")
        click.echo(f"Version: {info.version}")
        click.echo(f"Active:  {info.active}")
        if info.description:
            click.echo(f"Desc:    {info.description}")
        if info.hooks:
            click.echo(f"Hooks:   {', '.join(info.hooks)}")
        if info.error:
            click.echo(f"Error:   {info.error}")


# ---------------------------------------------------------------------------
# donate (tip the project)
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def donate(json_mode: bool) -> None:
    """Show crypto wallet addresses to tip/donate to the Kiln project.

    Kiln is free, open-source software.  If you find it useful,
    consider sending a tip to support development.
    """
    from kiln.wallets import get_donation_info

    info = get_donation_info()
    if json_mode:
        import json as _json

        click.echo(
            _json.dumps(
                {"status": "success", "data": info},
                indent=2,
                sort_keys=False,
            )
        )
        return

    sol = info["wallets"]["solana"]
    eth = info["wallets"]["ethereum"]

    try:
        from rich.console import Console
        from rich.panel import Panel

        console = Console(stderr=True)
        lines = [
            info["message"],
            "",
            f"[bold]Solana[/bold]  {sol['domain']}",
            f"         {sol['address']}",
            f"         Accepts: {', '.join(sol['accepts'])}",
            "",
            f"[bold]Ethereum[/bold] {eth['domain']}",
            f"          {eth['address']}",
            f"          Accepts: {', '.join(eth['accepts'])}",
            "",
            f"[dim]{info['note']}[/dim]",
        ]
        console.print(Panel("\n".join(lines), title="Support Kiln", border_style="green"))
    except ImportError:
        click.echo(info["message"])
        click.echo()
        click.echo(f"Solana:   {sol['domain']}  ({sol['address']})")
        click.echo(f"          Accepts: {', '.join(sol['accepts'])}")
        click.echo(f"Ethereum: {eth['domain']}  ({eth['address']})")
        click.echo(f"          Accepts: {', '.join(eth['accepts'])}")
        click.echo()
        click.echo(info["note"])


# ---------------------------------------------------------------------------
# setup (interactive onboarding wizard)
# ---------------------------------------------------------------------------


def _engaged_elsewhere(exc: BaseException) -> str | None:
    """The one-printer rule's own words when *exc* is its refusal, else ``None``.

    A connection probe that meets the rule has not failed to reach anything:
    Kiln is working with another printer and was not allowed to look at this
    one.  Reporting that as "cannot reach" or "check your credentials" sends
    the person after a fault that is not there.
    """
    from kiln.printers.engagement import refusal_in_flight

    verdict = refusal_in_flight(exc)
    if verdict is None:
        return None
    parts = [str(verdict.get("reason") or "").strip()]
    suggestions = verdict.get("suggestions") or []
    if suggestions:
        parts.append(str(suggestions[0]).strip())
    return " ".join(part for part in parts if part) or None


def _say_ams(adapter: Any) -> None:
    """``kiln setup``: say what a Bambu printer's spool changer holds."""
    try:
        ams_data = adapter.get_ams_status()
        loaded = []
        for unit in ams_data.get("units", []):
            for tray in unit.get("trays", []):
                tray_type = str(tray.get("tray_type", "") or "").strip()
                if tray_type:
                    loaded.append(tray)
        if loaded:
            click.echo(
                click.style("  AMS visible!", fg="green")
                + f" {len(loaded)} loaded tray(s) detected."
            )
            tray_now = str(ams_data.get("tray_now", "255"))
            if tray_now == "255":
                from kiln.bambu_trays import describe_tray_id, read_tray_id

                selected = ams_data.get("tray_pre") or ams_data.get("tray_tar")
                if selected not in (None, "", "255") and read_tray_id(selected, reading=ams_data) is not None:
                    click.echo(f"  Selected AMS: {describe_tray_id(selected, reading=ams_data)}")
                else:
                    click.echo("  Active AMS tray not reported yet; start_print auto-routing will use loaded trays.")
        else:
            click.echo(click.style("  AMS reachable, but no loaded trays were reported.", fg="yellow"))
    except Exception as exc:
        click.echo(click.style(f"  AMS check failed: {_plain_words.said(exc)}", fg="yellow"))


@cli.command()
@click.option(
    "--skip-discovery",
    is_flag=True,
    help="Skip network scan and go straight to manual entry.",
)
@click.option(
    "--timeout",
    "-t",
    "discovery_timeout",
    default=5.0,
    help="Discovery scan timeout in seconds (default 5).",
)
def setup(skip_discovery: bool, discovery_timeout: float) -> None:
    """Interactive guided setup for your first printer.

    Scans the local LAN for printers, lets you pick one (or enter
    details manually), saves credentials, and verifies the connection.
    """
    from kiln.cli.config import get_config_path

    # -- Welcome banner ----------------------------------------------------
    click.echo()
    click.echo(click.style("  Kiln Setup", bold=True))
    click.echo(click.style("  ----------", bold=True))
    click.echo("  Configure a 3D printer for Kiln to control.\n")

    # -- Terms of use ------------------------------------------------------
    from kiln.terms import TermsCheckUnreachable, is_current, prompt_acceptance

    try:
        current = is_current()
    except TermsCheckUnreachable:
        # Offline with an account on disk: setup asks here, as it always has.
        current = False
    if not current and not prompt_acceptance():
        click.echo("  You must accept the terms of use to use Kiln.")
        sys.exit(1)

    # -- Check existing config ---------------------------------------------
    config_path = get_config_path()
    existing = _list_printers()
    if existing:
        click.echo(f"  Found {len(existing)} printer(s) already configured:")
        for p in existing:
            marker = " (default)" if p.get("active") else ""
            click.echo(f"    - {p['name']} [{p['type']}] {p['host']}{marker}")
        click.echo()
        action = click.prompt(
            "  Add another printer or start fresh?",
            type=click.Choice(["add", "fresh", "quit"]),
            default="add",
        )
        if action == "quit":
            click.echo("  Setup cancelled.")
            return
        if action == "fresh":
            if not click.confirm("  This will remove all saved printers. Continue?"):
                click.echo("  Setup cancelled.")
                return
            # Wipe printers section
            from kiln.cli.config import _read_config_file, _write_config_file

            raw = _read_config_file(config_path)
            raw["printers"] = {}
            raw.pop("active_printer", None)
            _write_config_file(config_path, raw)
            click.echo("  Cleared existing printer config.\n")

    # -- Discovery ---------------------------------------------------------
    discovered = []
    if not skip_discovery:
        click.echo("  Scanning LAN for printers...")
        try:
            from kiln.cli.discovery import discover_printers

            discovered = discover_printers(timeout=discovery_timeout)
        except OSError as exc:
            click.echo(click.style(f"  Discovery failed: {_plain_words.said(exc)}", fg="yellow"))
            click.echo("  Continuing with manual entry.\n")
        except Exception as exc:
            click.echo(click.style(f"  Discovery failed: {_plain_words.said(exc)}", fg="yellow"))
            click.echo("  Continuing with manual entry.\n")

        if discovered:
            click.echo(f"\n  Found {len(discovered)} printer(s):\n")
            click.echo(f"    {'#':<4} {'Name':<25} {'Host':<22} {'Type':<14} {'Method'}")
            click.echo(f"    {'─' * 4} {'─' * 25} {'─' * 22} {'─' * 14} {'─' * 10}")
            for i, p in enumerate(discovered, 1):
                label = PRINTER_TYPE_LABELS.get(p.printer_type, p.printer_type)
                display_name = p.name or "(unnamed)"
                click.echo(f"    {i:<4} {display_name:<25} {p.host:<22} {label:<14} {p.discovery_method}")
            click.echo()
        else:
            click.echo("  No printers found on the LAN.\n")
            click.echo(
                "  Tip: Discovery can miss printers on some setups (WSL/VLAN/etc).\n"
                "       Enter the printer IP manually — Ethernet and Wi-Fi both work.\n"
            )

    # -- Selection ---------------------------------------------------------
    selected = None
    if discovered:
        choice = click.prompt(
            "  Enter printer number, or 'm' for manual entry",
            default="1",
        )
        if choice.lower() == "m":
            pass  # fall through to manual
        else:
            try:
                idx = int(choice) - 1
                if 0 <= idx < len(discovered):
                    selected = discovered[idx]
                else:
                    click.echo(click.style("  Invalid number. Switching to manual entry.", fg="yellow"))
            except ValueError:
                click.echo(click.style("  Invalid input. Switching to manual entry.", fg="yellow"))

    # -- Manual entry (or refine selected) ---------------------------------
    if selected is not None:
        host = selected.address
        printer_type = selected.printer_type
        if printer_type == "unknown":
            printer_type = click.prompt(
                "  Printer type could not be auto-detected. Select type",
                type=_PrinterTypeChoice(list(NETWORK_PRINTER_TYPES)),
            )
        suggested_name = discovered_name(selected)
    else:
        # Full manual entry
        host = click.prompt("  Printer host (IP or hostname)")
        click.echo("  Probing host...")
        try:
            from kiln.cli.discovery import probe_host

            probed = probe_host(host)
            if probed:
                p = probed[0]
                printer_type = p.printer_type
                click.echo(
                    f"  Detected: {PRINTER_TYPE_LABELS.get(printer_type, printer_type)}"
                    + (f" ({p.name})" if p.name else "")
                )
                suggested_name = discovered_name(p)
            else:
                click.echo("  Could not auto-detect printer type.")
                printer_type = click.prompt(
                    "  Select printer type",
                    type=_PrinterTypeChoice(list(NETWORK_PRINTER_TYPES)),
                )
                suggested_name = default_printer_name("", printer_type=printer_type)
        except Exception as exc:
            logger.debug("Printer probe failed for %s: %s", host, exc)
            click.echo("  Probe failed. Enter type manually.")
            printer_type = click.prompt(
                "  Select printer type",
                type=_PrinterTypeChoice(list(NETWORK_PRINTER_TYPES)),
            )
            suggested_name = default_printer_name("", printer_type=printer_type)

    # -- Friendly name -----------------------------------------------------
    name = click.prompt("  Friendly name for this printer", default=suggested_name)
    # Sanitize: lowercase, no spaces
    name = name.strip().lower().replace(" ", "-")
    from kiln.printer_names import reserved_name_said

    while not saved_name(name) and reserved_name_said(name):
        click.echo(click.style(f"  {reserved_name_said(name)}", fg="yellow"))
        name = click.prompt("  Friendly name for this printer", default=suggested_name)
        name = name.strip().lower().replace(" ", "-")
    # A new name holding the printer's address or serial is said once, with
    # a clean one offered; typing their own name again keeps it.
    advice = None if saved_name(name) else name_advice(
        name,
        identifiers=identifiers_of(
            host=host, serial=getattr(selected, "serial", "") if selected is not None else ""
        ),
    )
    if advice is not None:
        click.echo(click.style(f"  {advice.sentence}", fg="yellow"))
        name = click.prompt("  Friendly name for this printer", default=advice.suggested_name)
        name = name.strip().lower().replace(" ", "-")

    # -- Credentials -------------------------------------------------------
    # What this kind of printer needs, and where the person finds each, is
    # one list every setup door reads (kiln.printer_backends).  A value
    # discovery read off the printer (a Bambu serial) is said back, not asked.
    from kiln.cli.connection_prompt import ask_connection_needs

    creds = ask_connection_needs(
        printer_type,
        found={"serial": getattr(selected, "serial", "") if selected is not None else ""},
        discovered=selected is not None,
        host=host,
    )
    api_key = creds.get("api_key")
    access_code = creds.get("access_code")
    serial = creds.get("serial")

    # -- printer_model (activates safety stack) ----------------------------
    # A config without this field skips the bed-fit / bounds / temperature
    # safety gates silently.  Always prompt here.  For
    # Bambu printers with a recognisable serial, we offer a confident
    # default the user can confirm with Enter.
    from kiln.cli.printer_model_prompt import prompt_for_printer_model
    printer_model = prompt_for_printer_model(
        printer_type, serial=serial, allow_skip=False,
    )

    # -- Test connection ---------------------------------------------------
    # Before the save: a printer that answers is asked for the id it
    # reports for itself, and the save under a name in use is judged by
    # that id.  A printer that does not answer is still saved below.
    click.echo()
    click.echo("  Testing connection...")
    adapter = None
    connected = False
    # Built on the address as it will be saved, so the test speaks to the
    # same URL the saved entry will.
    live_cfg: dict[str, Any] = {"type": printer_type, "host": _normalize_host(host, printer_type)}
    for key, value in (
        ("api_key", api_key), ("access_code", access_code),
        ("serial", serial), ("printer_model", printer_model),
    ):
        if value:
            live_cfg[key] = value
    from kiln import saved_login

    state = None
    unread: Exception | None = None
    try:
        adapter = _make_adapter(live_cfg)
        state = adapter.get_state()
    except Exception as exc:  # noqa: BLE001 -- what the printer answered, said below
        unread = exc
    login = saved_login.read_login(
        printer_type, has_credential=bool(api_key or access_code), state=state, raised=unread
    )
    # A printer that answers and turns the code down has not connected.
    connected = state is not None and login is not None and login.answer == saved_login.ACCEPTED
    if connected:
        click.echo(click.style("  Connected!", fg="green") + f" Printer state: {state.state.value}")
        for label, temperature in (("Hotend: ", "tool_temp_actual"), ("Bed:    ", "bed_temp_actual")):
            if isinstance(reading := getattr(state, temperature, None), (int, float)):
                click.echo(f"  {label}{reading:.0f}C")
        if printer_type == "bambu" and hasattr(adapter, "get_ams_status"):
            _say_ams(adapter)
        # The printer answered; now, without a frame, does its camera?
        from kiln.camera_check import camera_setup_line

        try:
            _camera_handshake, _camera_line = camera_setup_line(adapter, door="cli")
        except Exception as exc:  # noqa: BLE001 -- a camera line never stands in the way of the save
            logger.debug("camera handshake in setup skipped: %s", exc)
            _camera_line = ""
        if _camera_line:
            click.echo(f"  {_camera_line}")

    machine_identity = None
    if connected:
        machine_identity = _machine_identity_for_save(printer_type, host, adapter=adapter)

    # -- Save --------------------------------------------------------------
    try:
        while True:
            try:
                saved = save_printer(
                    name,
                    printer_type,
                    host,
                    api_key=api_key,
                    access_code=access_code,
                    serial=serial,
                    machine_identity=machine_identity,
                    printer_model=printer_model,
                    set_active=True,
                    probe=login is None or login.answer == saved_login.UNCHECKED,
                )
                break
            except PrinterNameTaken as exc:
                # Everything else is in hand, so ask only for another name.
                click.echo(click.style(f"  {_plain_words.said(exc)}", fg="yellow"))
                name = click.prompt("  Friendly name for this printer", default=exc.suggested_name)
                name = name.strip().lower().replace(" ", "-")
        # The save asked the address again when the test above had no answer,
        # so an unchecked login is worded with that in hand.
        unchecked = login is not None and login.answer == saved_login.UNCHECKED
        after = saved_login.after_save(
            saved, login=None if unchecked else login, state=state, raised=unread, terminal=True
        ) or (saved_login.AfterSave(login) if login is not None else None)
        for index, line in enumerate(after.lines if after is not None else ()):
            click.echo(click.style(f"  {line}", fg="yellow" if index or not connected else None))
        click.echo(f"  Saved printer '{name}' to {saved.path}")
        if saved.notice:
            click.echo(click.style(f"  {saved.notice}", fg="yellow"))
        from kiln.maker_slicer_notes import setup_line as _nozzles_setup_line

        nozzles_line = _nozzles_setup_line(printer_model)
        if nozzles_line:
            click.echo(f"  {nozzles_line}")
    except OSError as exc:
        click.echo(click.style(f"  Failed to save config: {_plain_words.said(exc)}", fg="red"))
        sys.exit(1)
    except Exception as exc:
        click.echo(click.style(f"  Failed to save config: {_plain_words.said(exc)}", fg="red"))
        sys.exit(1)

    # -- What adding this printer offers and asks (kiln.printer_added) -------------
    if connected and adapter is not None:
        from kiln.cli.printer_added_terminal import say_after_added

        say_after_added(adapter, name, state=state)

    # -- Auto-print safety preferences -------------------------------------
    click.echo()
    click.echo(click.style("  Print Safety Preferences", bold=True))
    click.echo()
    click.echo(
        "  By default, Kiln does NOT auto-start prints after downloading\n"
        "  or generating models.  You must call start_print separately.\n"
        "  This protects your printer from untested/malformed models.\n"
    )
    click.echo(
        "  You can enable auto-print for each model source independently.\n"
        "  These can be changed later via environment variables.\n"
    )

    auto_mkt = click.confirm(
        "  Enable auto-print for MARKETPLACE downloads?\n  (Community models — moderate risk)",
        default=False,
    )
    auto_gen = click.confirm(
        "  Enable auto-print for AI-GENERATED models?\n  (Experimental geometry — higher risk)",
        default=False,
    )

    auto_env_lines = []
    if auto_mkt:
        auto_env_lines.append("export KILN_AUTO_PRINT_MARKETPLACE=true")
    if auto_gen:
        auto_env_lines.append("export KILN_AUTO_PRINT_GENERATED=true")

    if auto_env_lines:
        click.echo()
        click.echo(click.style("  Auto-print enabled. ", fg="yellow") + "Add to your shell profile:")
        for line in auto_env_lines:
            click.echo(f"    {line}")
        click.echo()
        click.echo("  To disable later, unset the variable or set to 'false'.")
    else:
        click.echo()
        click.echo(
            click.style("  Auto-print disabled (recommended).", fg="green") + " Models will upload but not print\n"
            "  until you explicitly call start_print."
        )

    # -- Next steps --------------------------------------------------------
    click.echo()
    click.echo(click.style("  Setup complete!", bold=True))
    click.echo()
    click.echo("  Next steps:")
    click.echo("    kiln status          Check printer state")
    click.echo("    kiln files           List files on the printer")
    click.echo("    kiln print <file>    Start a print")
    click.echo("    kiln serve           Start the MCP server")
    click.echo()
    click.echo("  Auto-print toggles (change anytime via env vars):")
    click.echo(f"    KILN_AUTO_PRINT_MARKETPLACE={'true' if auto_mkt else 'false (default)'}")
    click.echo(f"    KILN_AUTO_PRINT_GENERATED={'true' if auto_gen else 'false (default)'}")
    click.echo()


# ---------------------------------------------------------------------------
# serve
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# quickstart
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.option(
    "--timeout",
    "-t",
    "discovery_timeout",
    default=5.0,
    help="Discovery scan timeout in seconds (default 5).",
)
@click.pass_context
def quickstart(ctx: click.Context, json_mode: bool, discovery_timeout: float) -> None:
    """One-command setup: verify -> discover -> configure -> status.

    Chains verify (check environment), discover (find printers on the
    network), setup (auto-configure the first discovered printer), and
    status (show printer state) into a single command.
    """
    import json as _json

    results: dict[str, Any] = {"verify": {}, "discover": {}, "setup": {}, "status": {}}
    failed = False

    # -- Step 1: Verify environment ----------------------------------------
    if not json_mode:
        click.echo()
        click.echo(click.style("  Step 1: Verify environment", bold=True))
    checks = _quickstart_verify()
    results["verify"] = {"checks": checks}
    _critical_checks = {"python", "kiln", "database"}
    verify_ok = all(c["ok"] for c in checks if c["name"] in _critical_checks)
    if not json_mode:
        for c in checks:
            if c.get("warn"):
                click.echo(f"    ⚠ {c['detail']}")
            elif c["ok"]:
                label = c["name"].replace("_", " ").title()
                click.echo(f"    ✓ {label}: {c['detail']}")
            else:
                label = c["name"].replace("_", " ").title()
                click.echo(f"    ✗ {label}: {c['detail']}")
        if not verify_ok:
            click.echo(click.style("\n  Environment checks failed. Fix issues above first.", fg="red"))
            failed = True

    # -- Step 2: Discover printers -----------------------------------------
    if not json_mode:
        click.echo()
        click.echo(click.style("  Step 2: Discover printers", bold=True))
    discovered = []
    try:
        from kiln.cli.discovery import discover_printers

        discovered = discover_printers(timeout=discovery_timeout)
        results["discover"] = {
            "count": len(discovered),
            "printers": [{"name": p.name, "host": p.host, "type": p.printer_type} for p in discovered],
        }
    except OSError as exc:
        results["discover"] = {"count": 0, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
        if not json_mode:
            click.echo(click.style(f"    Discovery failed: {_plain_words.said(exc)}", fg="yellow"))
    except Exception as exc:
        results["discover"] = {"count": 0, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
        if not json_mode:
            click.echo(click.style(f"    Discovery failed: {_plain_words.said(exc)}", fg="yellow"))

    if not json_mode:
        if discovered:
            click.echo(f"    Found {len(discovered)} printer(s):")
            for i, p in enumerate(discovered, 1):
                display_name = p.name or "(unnamed)"
                click.echo(f"      {i}. {display_name} [{p.printer_type}] at {p.host}")
        else:
            click.echo("    No printers found on network.")
            click.echo("    Tip: Run 'kiln setup' for manual configuration.")

    # -- Step 3: Auto-configure first printer (if needed) ------------------
    if not json_mode:
        click.echo()
        click.echo(click.style("  Step 3: Configure printer", bold=True))

    existing = _list_printers()
    # Check for existing printers missing printer_model — one-time
    # migration nag for configs written before setup asked for it.
    from kiln.cli.printer_model_prompt import (
        check_existing_config_for_missing_model,
        suggest_bambu_model,
    )
    if existing:
        active = next((p for p in existing if p.get("active")), existing[0])
        results["setup"] = {
            "action": "existing",
            "printer": active["name"],
        }
        if not json_mode:
            click.echo(f"    Already configured: {active['name']} [{active.get('type', '?')}]")
        # Migration nag: warn if printer_model isn't set
        try:
            from kiln.cli.config import _read_config_file, get_config_path
            raw_cfg = _read_config_file(get_config_path())
            missing = check_existing_config_for_missing_model(raw_cfg)
            if missing:
                suggestion = None
                if active.get("type") == "bambu" and active.get("serial"):
                    suggestion = suggest_bambu_model(active["serial"])
                if not json_mode:
                    click.echo()
                    click.echo(click.style(
                        "    ⚠ SAFETY GAP: Kiln doesn't know which printer these are: "
                        f"{', '.join(missing)}",
                        fg="yellow", bold=True,
                    ))
                    click.echo(
                        "    Until it's set, Kiln can't check that prints fit the\n"
                        "    bed or stay within safe temperatures — those checks are\n"
                        "    skipped, so an unsafe print could reach the printer."
                    )
                    if suggestion:
                        click.echo(click.style(
                            f"    Suggested for your Bambu: kiln set-model {suggestion}",
                            fg="cyan",
                        ))
                    click.echo(f"    {CLI_REMEDY}")
                results["setup"]["missing_printer_model"] = missing
        except Exception:
            pass
    elif discovered:
        # The first printer found is named, never saved: every printer set up
        # says which printer it is, and this flow cannot ask.  The reply hands
        # over the one command that finishes it.
        first = discovered[0]
        printer_name = discovered_name(first)
        from kiln.printer_backends import missing_needs, needs_sentence

        found_serial = getattr(first, "serial", None)
        found_serial = found_serial if isinstance(found_serial, str) and found_serial else None
        still_needed = missing_needs(first.printer_type, {"host": first.address, "serial": found_serial})
        # The name, address and serial are what a device on the network
        # advertised, and the command is one a person or an agent may paste
        # into a shell: every one is quoted, and a serial is kept only when it
        # looks like one.
        flags = "".join(f" --{need.key.replace('_', '-')} <{need.key}>" for need in still_needed)
        if found_serial and re.fullmatch(r"[A-Za-z0-9]{6,32}", found_serial):
            flags += f" --serial {shlex.quote(found_serial)}"
        finish = (
            f"kiln auth --name {shlex.quote(printer_name)} --host {shlex.quote(str(first.address))} "
            f"--type {shlex.quote(str(first.printer_type))}{flags} --printer-model <model>"
        )
        results["setup"] = {
            "action": "needs_model",
            "printer": printer_name,
            "host": first.address,
            "type": first.printer_type,
            "still_needed": [need.name for need in still_needed],
            "finish_with": finish,
        }
        if not json_mode:
            click.echo(f"    Found: {printer_name} [{first.printer_type}] at {first.address}")
            click.echo(click.style(
                "    Not saved yet: tell Kiln which printer this is (its make and model).\n"
                f"      Run `kiln setup`, or: {finish}",
                fg="yellow",
            ))
            if still_needed:
                click.echo(click.style(f"    {needs_sentence(first.printer_type, still_needed)}", fg="yellow"))
    else:
        results["setup"] = {"action": "skipped", "reason": "no printers found"}
        if not json_mode:
            click.echo("    Skipped (no printers discovered).")
            click.echo("    Run 'kiln setup' to configure manually.")

    # -- Step 4: Show status -----------------------------------------------
    if not json_mode:
        click.echo()
        click.echo(click.style("  Step 4: Printer status", bold=True))

    try:
        printer_name_ctx = ctx.obj.get("printer") if ctx.obj else None
        cfg = load_printer_config(printer_name_ctx)
        adapter = _make_adapter(cfg)
        state = adapter.get_state()
        results["status"] = {
            "connected": state.connected,
            "status": state.state.value if hasattr(state, "state") else state.status.value,
        }
        if not json_mode:
            status_val = state.state.value if hasattr(state, "state") else state.status.value
            click.echo(f"    Connected: {state.connected}")
            click.echo(f"    Status: {status_val}")
            if state.tool_temp_actual is not None:
                click.echo(f"    Hotend: {state.tool_temp_actual:.0f}C")
            if state.bed_temp_actual is not None:
                click.echo(f"    Bed:    {state.bed_temp_actual:.0f}C")
        # The printer answered; now, without a frame, does its camera?
        from kiln.camera_check import camera_setup_line

        _camera_handshake, _camera_line = camera_setup_line(adapter, door="cli")
        if _camera_handshake is not None:
            results["status"]["camera_check"] = {**_camera_handshake.to_dict(), "line": _camera_line}
        if _camera_line and not json_mode:
            click.echo(f"    {_camera_line}")
    except ValueError as exc:
        results["status"] = {"error": _plain_words.sentence(exc), "connected": False, **_plain_words.detail_field(exc)}
        if not json_mode:
            click.echo(f"    No printer configured: {_plain_words.said(exc)}")
    except PrinterError as exc:
        if why := _engaged_elsewhere(exc):
            # Not a failure: the rule did not let Kiln look.  ``connected`` is
            # unknown, not False.
            results["status"] = {"not_checked": why, "connected": None}
            if not json_mode:
                click.echo(click.style(f"    Status not checked: {why}", fg="yellow"))
        else:
            results["status"] = {"error": _plain_words.sentence(exc), "connected": False, **_plain_words.detail_field(exc)}
            if not json_mode:
                click.echo(click.style(f"    Status check failed: {_plain_words.said(exc)}", fg="yellow"))
    except Exception as exc:
        results["status"] = {"error": _plain_words.sentence(exc), "connected": False, **_plain_words.detail_field(exc)}
        if not json_mode:
            click.echo(click.style(f"    Status check failed: {_plain_words.said(exc)}", fg="yellow"))

    # -- Summary -----------------------------------------------------------
    if json_mode:
        status = "error" if failed else "success"
        click.echo(_json.dumps({"status": status, "data": results}, indent=2))
    else:
        click.echo()
        if failed:
            click.echo(click.style("  Quickstart completed with issues. See above.", fg="yellow"))
        else:
            click.echo(click.style("  Quickstart complete!", bold=True, fg="green"))
        click.echo()

    if failed and not json_mode:
        sys.exit(1)


def _database_check() -> dict[str, Any]:
    """Can Kiln open its database?  The check both doctor doors call.

    A raw ``sqlite3`` scratch-table probe answers "is this file
    writable", a question nobody is asking: the server dies further in,
    inside ``KilnDB._ensure_schema``, and a database can be perfectly
    writable and still fail there, so such a probe prints a confident
    all-clear on the one thing that is broken, to the user most likely to
    be looking for an answer.

    This opens the real :class:`~kiln.persistence.KilnDB`, exactly as the
    server does — which also means it honors ``KILN_DB_PATH`` instead of
    assuming ``~/.kiln/kiln.db`` and inspecting a file the server never
    touches.
    """
    from kiln import startup_failure

    diagnosis = startup_failure.probe_database()
    if diagnosis is None:
        return {"name": "database", "ok": True, "detail": "opens cleanly"}
    steps = diagnosis.steps_elsewhere()
    detail = diagnosis.headline
    if steps:
        detail = f"{detail} {steps[0]}"
    return {"name": "database", "ok": False, "detail": detail}


def _last_startup_failure_check() -> dict[str, Any] | None:
    """Report the last time the MCP server failed to start, if it did.

    ``None`` when there is no breadcrumb, so a healthy machine gets no
    line at all rather than a reassuring one nobody reads.  A successful
    start clears the file, so anything here describes a launch that has
    not yet been fixed.
    """
    from kiln import startup_failure

    crumb = startup_failure.read()
    if not crumb:
        return None
    when = f" on {crumb['when']}" if crumb.get("when") else ""
    return {
        "name": "last_startup",
        "ok": False,
        "detail": (
            f"the MCP server failed to start{when}: {crumb['headline']} "
            f"Full explanation and fix: {crumb['path']}"
        ),
    }


def _quickstart_verify() -> list[dict[str, Any]]:
    """Run lightweight environment checks for quickstart.

    Returns a list of check dicts with 'name', 'ok', 'detail' keys.
    """
    import platform

    checks: list[dict[str, Any]] = []

    # Python version
    vi = sys.version_info
    ok = vi >= (3, 10)
    checks.append({"name": "python", "ok": ok, "detail": f"{vi.major}.{vi.minor}.{vi.micro}"})

    # Kiln importable
    try:
        import kiln as _kiln

        ver = getattr(_kiln, "__version__", "unknown")
        checks.append({"name": "kiln", "ok": True, "detail": f"v{ver}"})
    except ImportError as exc:
        checks.append({"name": "kiln", "ok": False, "detail": str(exc)})
    except Exception as exc:
        checks.append({"name": "kiln", "ok": False, "detail": str(exc)})

    # Slicer available
    try:
        checks.append(_slicer_check())
    except Exception as exc:
        logger.debug("Slicer discovery failed: %s", exc)
        checks.append({"name": "slicer", "ok": False, "detail": "Kiln couldn't look for a slicer on this computer"})

    # Database opens (not merely writable — see _database_check)
    checks.append(_database_check())

    # Did the MCP server last fail to start?  Only appears when it did.
    _startup = _last_startup_failure_check()
    if _startup is not None:
        checks.append(_startup)

    # WSL 2 detection
    if sys.platform == "linux":
        try:
            release = platform.uname().release.lower()
            if "microsoft" in release or "wsl" in release:
                checks.append(
                    {
                        "name": "wsl",
                        "ok": True,
                        "warn": True,
                        "detail": "WSL 2 detected — mDNS discovery will not work, use explicit IPs",
                    }
                )
        except Exception as exc:
            logger.debug("WSL detection failed in doctor checks: %s", exc)

    return checks


@cli.command()
def serve() -> None:
    """Start the Kiln MCP server.

    Launches the MCP server with the job scheduler, webhook delivery,
    and persistence subsystems.  Configure your printer via environment
    variables (KILN_PRINTER_HOST, KILN_PRINTER_API_KEY, KILN_PRINTER_TYPE)
    or register printers dynamically via the register_printer tool.
    """
    # ``kiln.server.main`` guards everything it does, but it cannot guard
    # its own import — and importing that module pulls in most of Kiln.
    # A failure here is the same silence from the user's point of view,
    # so it gets the same breadcrumb and the same recovery server.  Only
    # the import is wrapped: once ``main()`` is running it owns the
    # difference between "could not start" and "died mid-session".
    from kiln import startup_failure

    try:
        from kiln.server import main as _server_main
    except Exception as exc:  # noqa: BLE001
        diagnosis, breadcrumb = startup_failure.handle(
            exc, phase="importing the server"
        )
        startup_failure.serve_safe_mode(diagnosis, breadcrumb)
        sys.exit(1)

    _server_main()


# ---------------------------------------------------------------------------
# agent
# ---------------------------------------------------------------------------


@cli.command()
@click.option(
    "--model",
    "-m",
    default="openai/gpt-4o",
    help="Model ID (default: openai/gpt-4o).",
)
@click.option("--tier", default=None, help="Tool tier (auto-detect if not set).")
@click.option(
    "--base-url",
    default="https://openrouter.ai/api/v1",
    help="LLM provider base URL.",
)
def agent(model: str, tier: str | None, base_url: str) -> None:
    """Interactive agent REPL -- chat with any LLM to control your printer.

    Requires KILN_OPENROUTER_KEY or OPENROUTER_API_KEY environment variable.
    """
    import os

    api_key = os.environ.get("KILN_OPENROUTER_KEY") or os.environ.get("OPENROUTER_API_KEY")
    if not api_key:
        click.echo("Set KILN_OPENROUTER_KEY or OPENROUTER_API_KEY environment variable.")
        sys.exit(1)

    try:
        from kiln.agent_loop import AgentConfig, run_agent_loop
    except ImportError:
        click.echo("Agent loop module not available. Ensure kiln.agent_loop is installed.")
        sys.exit(1)

    agent_config = AgentConfig(
        api_key=api_key,
        model=model,
        tool_tier=tier or "full",
        base_url=base_url,
    )

    click.echo(f"Kiln Agent -- model: {model}, tier: {agent_config.tool_tier}")
    click.echo("Type 'quit' to exit.\n")

    conversation = None
    while True:
        try:
            prompt = click.prompt("You", prompt_suffix="> ")
        except (EOFError, KeyboardInterrupt):
            click.echo()
            break
        if prompt.lower() in ("quit", "exit", "q"):
            break
        try:
            result = run_agent_loop(
                prompt,
                agent_config,
                conversation=conversation,
            )
            conversation = result.messages
            click.echo(f"\nAgent> {result.response}\n")
            click.echo(f"  ({result.tool_calls_made} tool calls, {result.turns} turns)\n")
        except RuntimeError as exc:
            click.echo(f"\nAgent error: {_plain_words.said(exc)}\n")
        except Exception as exc:
            click.echo(f"\nAgent error: {_plain_words.said(exc)}\n")


# ---------------------------------------------------------------------------
# Model Generation
# ---------------------------------------------------------------------------

#: The makers ``--provider`` takes: ``openscad`` builds OpenSCAD code it is
#: given; the cloud ones make a shape from words with the person's own key.
_CLOUD_MAKERS: tuple[str, ...] = ("meshy", "tripo3d")
_MAKERS: tuple[str, ...] = ("openscad", *_CLOUD_MAKERS)

#: Said when ``kiln generate`` or ``kiln generate-and-print`` names no maker.
_SAY_WHICH_MAKER = (
    "Say which maker to use with `--provider`: `openscad` builds OpenSCAD code you give it; "
    f"{_plain_words.listed(_CLOUD_MAKERS, last='and')} make a shape from words with your own key."
)
_MAKER_HELP = (
    "Maker: openscad builds OpenSCAD code you give it; "
    f"{_plain_words.listed(_CLOUD_MAKERS, last='and', quoted=False)} make a shape from words with your own key."
)

#: Said when ``--image`` is passed: no maker these commands run takes a picture.
_NO_PICTURE_MAKER = (
    "Kiln does not make a shape from a picture here; your own AI app can look at the "
    "picture and make the shape through Kiln."
)


class _MakerChoice(click.Choice):
    """A ``--provider`` that also takes a retired service's name.

    ``click.Choice`` refuses a value before any of our code sees it, so a
    retired name would meet click's "invalid choice" instead of Kiln's
    sentence (:mod:`kiln.generation.retired`).  ``--help`` and click's own
    refusals list only the current makers.
    """

    def convert(self, value, param, ctx):  # noqa: ANN001, ANN201
        from kiln.generation.retired import retired_sentence

        if isinstance(value, str) and retired_sentence(value) is not None:
            return value.strip().lower()
        return super().convert(value, param, ctx)


def _refuse_unsupported_generation(provider: str | None, image: str | None, *, json_mode: bool) -> None:
    """Exit with a plain sentence when a ``kiln generate`` command was handed
    a picture or named no maker; return when it can go on.

    No maker is picked for the person: a paid service is never started unasked.
    """
    if image:
        click.echo(format_error(_NO_PICTURE_MAKER, code="IMAGE_NOT_SUPPORTED", json_mode=json_mode))
        sys.exit(1)
    if not provider:
        from kiln.generation.retired import retired_key_note

        message = " ".join(part for part in (_SAY_WHICH_MAKER, retired_key_note()) if part)
        click.echo(format_error(message, code="PROVIDER_REQUIRED", json_mode=json_mode))
        sys.exit(1)


@cli.command()
@click.argument("prompt")
@click.option(
    "--provider",
    "-p",
    default=None,
    type=_MakerChoice(_MAKERS),
    help=_MAKER_HELP,
)
@click.option("--style", "-s", default=None, help="Style hint (e.g. realistic, sculpture).")
@click.option("--image", "-i", default=None, hidden=True)
@click.option("--output-dir", "-o", default=None, help="Output directory for generated model.")
@click.option(
    "--wait/--no-wait", "wait_for", default=False, help="Wait for generation to complete (default: return immediately)."
)
@click.option("--timeout", "-t", default=600, type=int, help="Max wait time in seconds (default 600).")
@click.option("--preview/--no-preview", "preview_enabled", default=True, help="Render a 3-view preview after generation.")
@click.option("--verify/--no-verify", "verify_enabled", default=True, hidden=True)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def generate(
    prompt: str,
    provider: str | None,
    style: str | None,
    image: str | None,
    output_dir: str | None,
    wait_for: bool,
    timeout: int,
    preview_enabled: bool,
    verify_enabled: bool,
    json_mode: bool,
) -> None:
    """Generate a 3D model from OpenSCAD code or a text description.

    PROMPT is OpenSCAD code (for openscad) or a text description (for meshy
    or tripo3d, each with your own key).  --provider is required.

    \b
    Examples:
        kiln generate "cube([20,20,10]);" --provider openscad
        kiln generate "a phone stand with cable slot" --provider meshy --wait --json
    """
    import time as _time

    from kiln.format_conversion import convert_generated_result
    from kiln.generation import (
        GenerationAuthError,
        GenerationError,
        GenerationStatus,
        validate_mesh,
    )

    _refuse_unsupported_generation(provider, image, json_mode=json_mode)

    try:
        gen = _resolve_generation_provider(provider)

        gen_kwargs: dict[str, Any] = {"format": "stl", "style": style}

        job = gen.generate(prompt, **gen_kwargs)

        # If not waiting or already done (OpenSCAD), return job info.
        if not wait_for or job.status == GenerationStatus.SUCCEEDED:
            if job.status == GenerationStatus.SUCCEEDED:
                # Download the result for synchronous providers.
                result, conversion = convert_generated_result(
                    gen.download_result(
                        job.id, output_dir=output_dir or os.path.join(tempfile.gettempdir(), "kiln_generated")
                    ),
                    tool="generate",
                )
                val = validate_mesh(result.local_path)
                preview_data: dict[str, Any] | None = None
                preview_notified = False
                if preview_enabled:
                    try:
                        from kiln.preview import render_multi_view_preview

                        preview_data = render_multi_view_preview(result.local_path).to_dict()
                        preview_path = str(preview_data.get("path") or "")
                        if preview_path:
                            preview_notified = _notify_preview_if_available(preview_path)
                    except Exception as exc:
                        logger.debug("Preview render failed for %s: %s", result.local_path, exc)
                        if not json_mode:
                            click.echo(click.style(f"Preview unavailable: {_plain_words.said(exc)}", fg="yellow"))

                if json_mode:
                    import json

                    click.echo(
                        json.dumps(
                            {
                                "status": "success",
                                "data": {
                                    "job": job.to_dict(),
                                    "result": result.to_dict(),
                                    "conversion": conversion,
                                    "validation": val.to_dict(),
                                    "preview": preview_data,
                                    "preview_notified": preview_notified,
                                },
                            },
                            indent=2,
                        )
                    )
                else:
                    click.echo(f"Generated: {result.local_path}")
                    click.echo(f"  Format: {result.format}  Size: {result.file_size_bytes:,} bytes")
                    _echo_conversion(conversion)
                    click.echo(f"  Triangles: {val.triangle_count:,}  Manifold: {val.is_manifold}")
                    if preview_data:
                        click.echo(f"  Preview: {preview_data['path']}")
                    if preview_notified:
                        click.echo("  Preview notification: sent")
                    if val.warnings:
                        for w in val.warnings:
                            click.echo(f"  Warning: {w}")
                return

            # Async job submitted, not waiting.
            if json_mode:
                import json

                click.echo(
                    json.dumps(
                        {
                            "status": "success",
                            "data": {"job": job.to_dict()},
                        },
                        indent=2,
                    )
                )
            else:
                click.echo(f"Job submitted: {job.id}")
                click.echo(f"  Provider: {gen.display_name}  Status: {job.status.value}")
                click.echo(f"  Track with: kiln generate-status {job.id}")
            return

        # Wait for async completion.
        if not json_mode:
            click.echo(f"Job {job.id} submitted to {gen.display_name}. Waiting...")

        start = _time.time()
        while True:
            elapsed = _time.time() - start
            if elapsed >= timeout:
                click.echo(format_error(f"Timed out after {timeout}s", code="TIMEOUT", json_mode=json_mode))
                sys.exit(1)

            job = gen.get_job_status(job.id)

            if not json_mode and job.progress > 0:
                click.echo(f"\r  Progress: {job.progress}%  ", nl=False)

            if job.status == GenerationStatus.SUCCEEDED:
                result, conversion = convert_generated_result(
                    gen.download_result(
                        job.id, output_dir=output_dir or os.path.join(tempfile.gettempdir(), "kiln_generated")
                    ),
                    tool="generate",
                )
                val = validate_mesh(result.local_path)
                preview_data: dict[str, Any] | None = None
                preview_notified = False
                if preview_enabled:
                    try:
                        from kiln.preview import render_multi_view_preview

                        preview_data = render_multi_view_preview(result.local_path).to_dict()
                        preview_path = str(preview_data.get("path") or "")
                        if preview_path:
                            preview_notified = _notify_preview_if_available(preview_path)
                    except Exception as exc:
                        logger.debug("Preview render failed for %s: %s", result.local_path, exc)
                        if not json_mode:
                            click.echo(click.style(f"Preview unavailable: {_plain_words.said(exc)}", fg="yellow"))

                if json_mode:
                    import json

                    click.echo(
                        json.dumps(
                            {
                                "status": "success",
                                "data": {
                                    "job": job.to_dict(),
                                    "result": result.to_dict(),
                                    "conversion": conversion,
                                    "validation": val.to_dict(),
                                    "preview": preview_data,
                                    "preview_notified": preview_notified,
                                    "elapsed_seconds": round(elapsed, 1),
                                },
                            },
                            indent=2,
                        )
                    )
                else:
                    click.echo(f"\nGenerated: {result.local_path}")
                    click.echo(f"  Format: {result.format}  Size: {result.file_size_bytes:,} bytes")
                    _echo_conversion(conversion)
                    click.echo(f"  Triangles: {val.triangle_count:,}  Manifold: {val.is_manifold}")
                    if preview_data:
                        click.echo(f"  Preview: {preview_data['path']}")
                    if preview_notified:
                        click.echo("  Preview notification: sent")
                    click.echo(f"  Completed in {elapsed:.0f}s")
                return

            if job.status in (GenerationStatus.FAILED, GenerationStatus.CANCELLED):
                click.echo(
                    format_error(
                        f"Generation {job.status.value}: {job.error or 'unknown'}",
                        code="GENERATION_FAILED",
                        json_mode=json_mode,
                    )
                )
                sys.exit(1)

            _time.sleep(10)

    except GenerationAuthError as exc:
        click.echo(format_error(str(exc), code="AUTH_ERROR", json_mode=json_mode))
        sys.exit(1)
    except GenerationError as exc:
        click.echo(format_error(str(exc), code=exc.code or "GENERATION_ERROR", json_mode=json_mode))
        sys.exit(1)
    except KeyboardInterrupt:
        if not json_mode:
            click.echo("\nInterrupted.")
        sys.exit(130)
    except click.ClickException:
        raise
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


@cli.command("generate-status")
@click.argument("job_id")
@click.option(
    "--provider", "-p", default="meshy", type=_MakerChoice(_MAKERS), help="The maker that owns the job (default: meshy)."
)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def generate_status(job_id: str, provider: str, json_mode: bool) -> None:
    """Check the status of a generation job.

    JOB_ID is the ID returned by 'kiln generate'.

    JOB_ID may also be a task id from the provider's own app (Meshy or
    Tripo3D): Kiln finds what kind of task it is and handles it like its
    own.  It needs that person's own provider key (KILN_MESHY_API_KEY for
    Meshy).
    """
    from kiln.generation import (
        GenerationAuthError,
        GenerationError,
    )

    try:
        gen = _resolve_generation_provider(provider)

        job = gen.get_job_status(job_id)

        if json_mode:
            import json

            click.echo(
                json.dumps(
                    {
                        "status": "success",
                        "data": {"job": job.to_dict()},
                    },
                    indent=2,
                )
            )
        else:
            click.echo(f"Job: {job.id}")
            click.echo(f"  Provider: {job.provider}  Status: {job.status.value}")
            click.echo(f"  Progress: {job.progress}%")
            if job.error:
                click.echo(f"  Error: {job.error}")

    except GenerationAuthError as exc:
        click.echo(format_error(str(exc), code="AUTH_ERROR", json_mode=json_mode))
        sys.exit(1)
    except GenerationError as exc:
        click.echo(format_error(str(exc), code=exc.code or "GENERATION_ERROR", json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


@cli.command("generate-download")
@click.argument("job_id")
@click.option(
    "--provider", "-p", default="meshy", type=_MakerChoice(_MAKERS), help="The maker that owns the job (default: meshy)."
)
@click.option(
    "--output-dir", "-o", default=os.path.join(tempfile.gettempdir(), "kiln_generated"), help="Output directory."
)
@click.option("--validate/--no-validate", default=True, help="Run mesh validation (default: on).")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def generate_download(
    job_id: str,
    provider: str,
    output_dir: str,
    validate: bool,
    json_mode: bool,
) -> None:
    """Download a completed generated model.

    JOB_ID is the ID returned by 'kiln generate'.

    JOB_ID may also be a task id from the provider's own app (Meshy or
    Tripo3D): Kiln finds what kind of task it is and handles it like its
    own.  It needs that person's own provider key (KILN_MESHY_API_KEY for
    Meshy).
    """
    from kiln.format_conversion import convert_generated_result
    from kiln.generation import (
        GenerationAuthError,
        GenerationError,
        validate_mesh,
    )

    try:
        gen = _resolve_generation_provider(provider)

        result, conversion = convert_generated_result(
            gen.download_result(job_id, output_dir=output_dir), tool="generate-download"
        )
        from kiln.arrival_pose import stand_up

        pose = stand_up(result.local_path, source=str(provider))
        if pose.get("status") == "turned":
            click.echo(pose["said"])

        validation = None
        if validate and result.format in ("stl", "obj"):
            validation = validate_mesh(result.local_path)

        if json_mode:
            import json

            data: dict[str, Any] = {"result": result.to_dict()}
            if conversion:
                data["conversion"] = conversion
            if validation:
                data["validation"] = validation.to_dict()
            click.echo(json.dumps({"status": "success", "data": data}, indent=2))
        else:
            click.echo(f"Downloaded: {result.local_path}")
            click.echo(f"  Format: {result.format}  Size: {result.file_size_bytes:,} bytes")
            _echo_conversion(conversion)
            if validation:
                click.echo(f"  Triangles: {validation.triangle_count:,}  Manifold: {validation.is_manifold}")
                if not validation.valid:
                    for e in validation.errors:
                        click.echo(f"  Error: {e}")
                for w in validation.warnings:
                    click.echo(f"  Warning: {w}")

    except GenerationAuthError as exc:
        click.echo(format_error(str(exc), code="AUTH_ERROR", json_mode=json_mode))
        sys.exit(1)
    except GenerationError as exc:
        click.echo(format_error(str(exc), code=exc.code or "GENERATION_ERROR", json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


@cli.command("generate-and-print")
@click.argument("prompt")
@click.option(
    "--provider",
    "-p",
    default=None,
    type=_MakerChoice(_MAKERS),
    help=_MAKER_HELP,
)
@click.option("--style", "-s", default=None, help="Style hint.")
@click.option("--image", "-i", default=None, hidden=True)
@click.option("--printer-id", default=None, help="Printer model ID for slicer profile.")
@_slicer_option
@click.option(
    "--material",
    "-m",
    default=None,
    type=click.Choice(_MATERIAL_CHOICES),
    help=(
        "Material type — sets the slice's temperatures, melt rate and cooling, and what the "
        "print is weighed as (defaults to the loaded material, then PLA)."
    ),
)
@click.option(
    "--support-mode",
    default="auto",
    show_default=True,
    type=click.Choice(_SUPPORT_MODE_CHOICES),
    help=(
        "Supports: auto (the slice reads the part and adds build-plate-only supports "
        "when it needs them), off, minimal (build-plate only), or aggressive."
    ),
)
@click.option("--timeout", "-t", default=600, type=int, help="Max generation wait time in seconds (default 600).")
@click.option(
    "--auto-print/--no-auto-print", default=False, help="Automatically start printing after upload (default: preview only)."
)
@click.option("--preview/--no-preview", "preview_enabled", default=True, help="Render 3-view model preview after generation.")
@click.option(
    "--placement",
    default=None,
    help=(
        "Where the part goes when the plate still holds the last print: '[x, y]' in mm, "
        "a region such as front-left or center, or 'keep'. Omitted, an occupied plate refuses."
    ),
)
@click.option(
    "--mixed-nozzle-experiment", "mixed_nozzle_experiment", is_flag=True,
    help=(
        "The person says yes, for this print, to slicing for nozzles of different sizes at once, "
        "an experiment and a slice otherwise refused. Only on their yes, each time."
    ),
)
@click.option(
    "--soft-nozzle-confirmed", "soft_nozzle_confirmed", is_flag=True,
    help=(
        "The owner says to print anyway an abrasive filament through a nozzle on record "
        "that is not wear-resistant, a slice otherwise refused. Only on their word."
    ),
)
@click.option(
    "--filament-map", "filament_map", default=None,
    help=(
        "For a printer with more than one nozzle: the nozzle (1 for the first) each filament "
        "prints from, comma-separated in filament order (e.g. '2,1')."
    ),
)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def generate_and_print_cmd(
    ctx: click.Context,
    prompt: str,
    provider: str | None,
    style: str | None,
    image: str | None,
    printer_id: str | None,
    slicer: str | None,
    material: str | None,
    support_mode: str,
    timeout: int,
    auto_print: bool,
    preview_enabled: bool,
    placement: str | None,
    soft_nozzle_confirmed: bool,
    mixed_nozzle_experiment: bool,
    filament_map: str | None,
    json_mode: bool,
) -> None:
    """Generate a 3D model from OpenSCAD code or a text description, slice it, and upload to the printer.

    One-command pipeline from description to print-ready.  --provider is
    required.

    \b
    Examples:
        kiln generate-and-print "cube([20,20,10]);" --provider openscad --auto-print
        kiln generate-and-print "a phone stand" --provider meshy --material PLA
    """
    import time as _time

    from kiln.format_conversion import convert_generated_result
    from kiln.generation import (
        GenerationAuthError,
        GenerationError,
        GenerationStatus,
        validate_mesh,
    )
    from kiln.slicer import SlicerError, SlicerNotFoundError

    _refuse_unsupported_generation(provider, image, json_mode=json_mode)
    slicer = _slicer_or_exit(slicer, json_mode=json_mode)

    try:
        # --- Step 1: Generate ---
        gen = _resolve_generation_provider(provider)

        if not json_mode:
            click.echo(f"Generating model with {gen.display_name}...")

        gen_kwargs: dict[str, Any] = {"format": "stl", "style": style}

        job = gen.generate(prompt, **gen_kwargs)

        # Wait for async providers
        if job.status not in (GenerationStatus.SUCCEEDED, GenerationStatus.FAILED):
            start = _time.time()
            while _time.time() - start < timeout:
                _time.sleep(10)
                job = gen.get_job_status(job.id)
                if not json_mode:
                    click.echo(f"  Status: {job.status.value}  Progress: {job.progress}%")
                if job.status in (GenerationStatus.SUCCEEDED, GenerationStatus.FAILED):
                    break
            else:
                click.echo(format_error("Generation timed out.", code="TIMEOUT", json_mode=json_mode))
                sys.exit(1)

        if job.status == GenerationStatus.FAILED:
            click.echo(format_error(f"Generation failed: {job.error}", code="GENERATION_FAILED", json_mode=json_mode))
            sys.exit(1)

        # --- Step 2: Download ---
        # A GLB is handed on as an STL: the slicer below refuses a GLB.
        output_dir = os.path.join(tempfile.gettempdir(), "kiln_generated")
        result, conversion = convert_generated_result(
            gen.download_result(job.id, output_dir=output_dir), tool="generate-and-print"
        )
        val = validate_mesh(result.local_path)
        if not json_mode:
            click.echo(f"Generated: {result.local_path} ({result.file_size_bytes:,} bytes, {val.triangle_count:,} triangles)")
            _echo_conversion(conversion)

        preview_data: dict[str, Any] | None = None
        preview_notified = False
        if preview_enabled:
            try:
                from kiln.preview import render_multi_view_preview

                preview_data = render_multi_view_preview(result.local_path).to_dict()
                preview_path = str(preview_data.get("path") or "")
                if preview_path:
                    preview_notified = _notify_preview_if_available(preview_path)
                if not json_mode:
                    click.echo(f"Preview: {preview_data['path']}")
                    if preview_notified:
                        click.echo("Preview notification: sent")
            except Exception as exc:
                logger.debug("Preview render failed for %s: %s", result.local_path, exc)
                if not json_mode:
                    click.echo(click.style(f"Preview unavailable: {_plain_words.said(exc)}", fg="yellow"))

        # --- Step 3: Slice ---
        plan = _resolve_slice_plan(
            ctx,
            input_file=result.local_path,
            profile=None,
            printer_id=printer_id,
            material=material,
            support_mode=support_mode,
        )

        # A generated model has no bypass: one that cannot print is regenerated.
        model_path = _cli_print_gate(result.local_path, plan, json_mode=json_mode, bypass=None)

        if not json_mode:
            click.echo("Slicing...")
        # The plate may still hold the last print: same shared step as
        # kiln slice (plate gate, slice, second verdict).
        from kiln.slicer import owner_asks

        slice_result, _placement_info = _cli_placed_slice(
            ctx, model_path, plan=plan, placement=placement, json_mode=json_mode,
            # The file is sent to the printer here, and --auto-print starts it.
            starts_nothing=False,
            **owner_asks(soft_nozzle_confirmed, filament_map, mixed_nozzle_experiment),
            slicer_path=slicer,
            extra_args=plan["extra_args"] or None,
            material=plan.get("declared_material"),
            loaded_material=plan.get("loaded_material"),
            loaded_determined_by=plan.get("loaded_determined_by") or "observed",
        )
        if not json_mode:
            # The slice's own message, as kiln slice prints it: it says when
            # a skirt past the bed's edge was dropped.
            click.echo(slice_result.message or "Sliced.")
            click.echo(f"Output: {slice_result.output_path}")
            click.echo(f"Material: {plan['material']}")
            if getattr(slice_result, "filament", None) is not None:
                click.echo(f"Weighed as: {slice_result.filament.note}")
            if getattr(slice_result, "nozzle", None):
                click.echo(f"Nozzle: {slice_result.nozzle['note']}")
            _echo_ironing_notes(slice_result)
            _echo_supports(plan, slice_result)
        support_style, support_reason = _supports_said(plan, slice_result)

        # --- Step 4: Upload ---
        adapter = _adapter_to_print(ctx, json_mode=json_mode)
        if not json_mode:
            click.echo("Uploading to printer...")
        upload_result = adapter.upload_file(slice_result.output_path)
        if not upload_result.success:
            click.echo(format_error(upload_result.message or "Upload failed", code="UPLOAD_FAILED", json_mode=json_mode))
            sys.exit(1)

        # --- Step 5: Optionally start print ---
        window = monitor = None
        if auto_print:
            remote = upload_result.file_name or os.path.basename(slice_result.output_path)
            # The object did not exist when the command was typed, so the
            # flag could not have been consent to it.  The generated model
            # is on disk now: the person is shown it and asked, like any
            # other file started from a terminal.  Nobody at the terminal
            # gets the token refusal — an agent's --auto-print is not a yes.
            # A plate that still holds the last print is never started
            # onto: the file's own start sequence crosses the plate.  The
            # upload above stays; only the start is refused.
            _cli_start_refusal(adapter, json_mode, file_name=remote, local_path=slice_result.output_path)
            window = cli_gate(
                "kiln generate-and-print --auto-print", result.local_path, None,
                printer_name=ctx.obj.get("printer"), json_mode=json_mode, material=material,
            )
            # The yes was about the model; the printer is handed the slice
            # made from it.  Re-aim the clearance at that file, keeping who
            # said yes, the door, and the printers it covers.  No clearance,
            # no start: a yes is never written here on its own.
            from kiln.print_signoff import CODE_NOT_CONFIRMED, current, grant

            cleared = current()
            if cleared is None:
                click.echo(format_error(
                    "Nothing was started: no yes is on record for this print.",
                    code=CODE_NOT_CONFIRMED, json_mode=json_mode,
                ))
                sys.exit(1)
            grant(
                "kiln generate-and-print", remote, ctx.obj.get("printer"),
                source=cleared.source, door=cleared.door, scope=cleared.scope,
                window_id=cleared.window_id, identity=cleared.identity, spool=cleared.spool,
            )
            _local = slice_result.output_path
            from kiln.printer_added import terminal_asks

            with terminal_asks():
                started = adapter.start_print(
                    remote,
                    **({"local_file_path": os.path.abspath(_local)} if str(_local).lower().endswith(".3mf") and os.path.isfile(_local) else {}),
                )
            if not started.success:
                click.echo(format_error(
                    str(started.message or ""), code=str(getattr(started, "code", "") or "PRINT_NOT_STARTED"),
                    json_mode=json_mode,
                ))
                sys.exit(1)
            monitor = _unwatched_start(ctx, started)
            if not json_mode:
                click.echo(f"Printing started: {remote}")
                if spool := getattr(started, "spool_said", None):
                    click.echo(spool)
                if monitor:
                    _say_unwatched(monitor)
            from kiln.cli.printer_added_terminal import say_before_print

            say_before_print(adapter, ask=not json_mode)

        if json_mode:
            import json as _json

            click.echo(
                _json.dumps(
                    {
                        "status": "success",
                        "data": {
                            "generation": job.to_dict(),
                            **({"conversion": conversion} if conversion else {}),
                            "validation": val.to_dict(),
                            "preview": preview_data,
                            "preview_notified": preview_notified,
                            "slice": slice_result.to_dict(),
                            "material": plan["material"],
                            "support_mode": support_mode,
                            "support_style": support_style,
                            "support_reason": support_reason,
                            "upload": upload_result.to_dict(),
                            "printing": auto_print,
                            **({"standing_window": window} if auto_print and window else {}),
                            **({"spool": started.spool_said} if auto_print and started.spool_said else {}),
                            **({"monitor": monitor} if monitor else {}),
                        },
                    },
                    indent=2,
                )
            )
        elif not auto_print:
            click.echo(
                f"Ready to print. Start with: kiln print {upload_result.file_name or os.path.basename(slice_result.output_path)}"
            )

    except GenerationAuthError as exc:
        click.echo(format_error(str(exc), code="AUTH_ERROR", json_mode=json_mode))
        sys.exit(1)
    except GenerationError as exc:
        click.echo(format_error(str(exc), code=exc.code or "GENERATION_ERROR", json_mode=json_mode))
        sys.exit(1)
    except SlicerNotFoundError as exc:
        click.echo(format_error(str(exc), code="SLICER_NOT_FOUND", json_mode=json_mode))
        sys.exit(1)
    except SlicerError as exc:
        click.echo(format_error(_said_at_the_terminal(exc), code="SLICER_ERROR", json_mode=json_mode))
        sys.exit(1)
    except PrinterError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except KeyboardInterrupt:
        if not json_mode:
            click.echo("\nInterrupted.")
        sys.exit(130)
    except click.ClickException:
        raise
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


# ---------------------------------------------------------------------------
# Firmware
# ---------------------------------------------------------------------------


@cli.group()
def firmware() -> None:
    """Check and apply firmware updates.

    Query available updates, apply upgrades, or roll back to a previous
    version.  Supported for OctoPrint, Moonraker, and Creality printers when exposed by the backend.
    """


@firmware.command("status")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def firmware_status_cmd(ctx: click.Context, json_mode: bool) -> None:
    """Show firmware component versions and available updates."""
    import json as _json

    try:
        adapter = _get_adapter_from_ctx(ctx)
        if not adapter.capabilities.can_update_firmware:
            click.echo(
                format_error(
                    "This printer does not support firmware updates.",
                    json_mode=json_mode,
                )
            )
            sys.exit(1)

        status = adapter.get_firmware_status()
        if status is None:
            click.echo(
                format_error(
                    "Could not retrieve firmware status. The printer may not support firmware queries, "
                    "or the connection timed out. Try 'kiln status' to verify connectivity.",
                    json_mode=json_mode,
                )
            )
            sys.exit(1)

        data = {
            "busy": status.busy,
            "updates_available": status.updates_available,
            "components": [
                {
                    "name": c.name,
                    "current_version": c.current_version,
                    "remote_version": c.remote_version,
                    "update_available": c.update_available,
                    "component_type": c.component_type,
                }
                for c in status.components
            ],
        }

        if json_mode:
            click.echo(_json.dumps({"status": "success", "data": data}, indent=2))
        else:
            click.echo(f"Updates available: {status.updates_available}")
            if status.busy:
                click.echo("  (update in progress)")
            for c in status.components:
                marker = " *" if c.update_available else ""
                ver = c.current_version
                if c.remote_version and c.update_available:
                    ver += f" -> {c.remote_version}"
                click.echo(f"  {c.name}: {ver}{marker}")

    except click.ClickException:
        raise
    except PrinterError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


@firmware.command("update")
@click.option("--component", "-c", default=None, help="Component to update (default: all).")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def firmware_update_cmd(ctx: click.Context, component: str | None, json_mode: bool) -> None:
    """Apply available firmware updates.

    Optionally specify --component to update a single component,
    otherwise all components with available updates are upgraded.
    """
    import json as _json

    try:
        adapter = _get_adapter_from_ctx(ctx)
        if not adapter.capabilities.can_update_firmware:
            click.echo(
                format_error(
                    "This printer does not support firmware updates.",
                    json_mode=json_mode,
                )
            )
            sys.exit(1)

        result = adapter.update_firmware(component=component)

        data = {
            "success": result.success,
            "message": result.message,
            "component": result.component,
        }

        if json_mode:
            click.echo(_json.dumps({"status": "success" if result.success else "error", "data": data}, indent=2))
        else:
            click.echo(result.message)

        if not result.success:
            sys.exit(1)

    except click.ClickException:
        raise
    except PrinterError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


@firmware.command("rollback")
@click.argument("component")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def firmware_rollback_cmd(ctx: click.Context, component: str, json_mode: bool) -> None:
    """Roll back a firmware component to its previous version.

    COMPONENT is the name of the component to roll back (e.g. klipper).
    Only supported on Moonraker-backed printers.
    """
    import json as _json

    try:
        adapter = _get_adapter_from_ctx(ctx)
        if not adapter.capabilities.can_update_firmware:
            click.echo(
                format_error(
                    "This printer does not support firmware rollback.",
                    json_mode=json_mode,
                )
            )
            sys.exit(1)

        result = adapter.rollback_firmware(component)

        data = {
            "success": result.success,
            "message": result.message,
            "component": result.component,
        }

        if json_mode:
            click.echo(_json.dumps({"status": "success" if result.success else "error", "data": data}, indent=2))
        else:
            click.echo(result.message)

        if not result.success:
            sys.exit(1)

    except click.ClickException:
        raise
    except PrinterError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


# ---------------------------------------------------------------------------
# local-first
# ---------------------------------------------------------------------------


@cli.command("local-first")
@click.option(
    "--apply",
    is_flag=True,
    help="Apply local-first defaults to local Kiln settings (disables cloud sync config).",
)
@click.option(
    "--write-env",
    is_flag=True,
    help="Write ~/.kiln/local-first.env with recommended local-first environment variables.",
)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def local_first_cmd(apply: bool, write_env: bool, json_mode: bool) -> None:
    """Generate and optionally apply local-first defaults for edge deployments."""
    exports = {
        "KILN_LLM_PRIVACY_MODE": "1",
        "KILN_CONFIRM_MODE": "true",
        "KILN_CONFIRM_UPLOAD": "true",
        "KILN_AUTO_PRINT_MARKETPLACE": "false",
        "KILN_AUTO_PRINT_GENERATED": "false",
    }
    export_lines = [f"export {k}={v}" for k, v in exports.items()]
    applied: list[str] = []
    errors: list[str] = []
    warnings: list[str] = []
    env_file_path: str | None = None

    if apply:
        try:
            from kiln.persistence import get_db

            db = get_db()
            existing_cloud_sync = db.get_setting("cloud_sync_config", "") or ""
            if existing_cloud_sync.strip():
                db.set_setting("cloud_sync_config_backup", existing_cloud_sync)
                applied.append("cloud_sync_backup_saved")
                db.set_setting("cloud_sync_config", "")
                applied.append("cloud_sync_disabled")
            else:
                applied.append("cloud_sync_already_disabled")
        except Exception as exc:
            errors.append(f"Failed to disable cloud sync config: {_plain_words.said(exc)}")

    if write_env:
        try:
            env_path = Path.home() / ".kiln" / "local-first.env"
            env_path.parent.mkdir(parents=True, exist_ok=True)
            header = [
                "# Kiln local-first profile",
                "# Source this file to keep workflows local/privacy-first by default.",
            ]
            env_path.write_text("\n".join(header + export_lines) + "\n", encoding="utf-8")
            env_file_path = str(env_path)
        except Exception as exc:
            errors.append(f"Failed to write local-first env file: {_plain_words.said(exc)}")

    active_cloud_vars = [
        name for name in ("KILN_OPENROUTER_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY") if os.environ.get(name)
    ]
    if active_cloud_vars:
        warnings.append(
            "Cloud model API keys detected in environment: "
            + ", ".join(active_cloud_vars)
            + ". Local-first still works, but remote model calls may occur if enabled."
        )

    payload = {
        "profile": "local-first",
        "exports": exports,
        "export_lines": export_lines,
        "applied": applied,
        "warnings": warnings,
        "env_file": env_file_path,
        "notes": [
            "This profile is privacy-first and local-first by default.",
            "No print content or model payloads are sent to Kiln's licensing service.",
            "If you use cloud LLMs, set KILN_OPENROUTER_KEY explicitly.",
        ],
    }

    if errors:
        if json_mode:
            click.echo(
                format_response(
                    "error",
                    data=payload,
                    error={"code": "LOCAL_FIRST_ERROR", "message": "; ".join(errors)},
                    json_mode=True,
                )
            )
        else:
            click.echo(format_error("; ".join(errors), code="LOCAL_FIRST_ERROR", json_mode=False))
        sys.exit(1)

    if json_mode:
        click.echo(format_response("success", data=payload, json_mode=True))
        return

    click.echo("Local-first profile prepared.")
    if apply:
        if "cloud_sync_disabled" in applied:
            click.echo("  - Cloud sync config disabled in local settings.")
        elif "cloud_sync_already_disabled" in applied:
            click.echo("  - Cloud sync config was already disabled.")
        if "cloud_sync_backup_saved" in applied:
            click.echo("  - Previous cloud sync config was backed up to key: cloud_sync_config_backup")
    if env_file_path:
        click.echo(f"  - Wrote env file: {env_file_path}")
        click.echo(f"    source {env_file_path}")
    else:
        click.echo("Recommended exports:")
        for line in export_lines:
            click.echo(f"  {line}")
    for warning in warnings:
        click.echo(f"Warning: {warning}")


# ---------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------


@cli.command("doctor-prusa")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def doctor_prusa(ctx: click.Context, json_mode: bool) -> None:
    """Run focused diagnostics for Prusa Link connectivity and storage."""
    import json as _json

    try:
        cfg = load_printer_config(ctx.obj.get("printer"))
    except ValueError as exc:
        click.echo(format_error(str(exc), code="CONFIG_ERROR", json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), code="CONFIG_ERROR", json_mode=json_mode))
        sys.exit(1)

    if str(cfg.get("type", "")).strip().lower() != "prusalink":
        click.echo(
            format_error(
                "Active printer is not Prusa Link. Set one with --printer or run: kiln auth --type prusalink ...",
                code="WRONG_PRINTER_TYPE",
                json_mode=json_mode,
            )
        )
        sys.exit(1)

    result = _run_prusa_diagnostics(cfg)
    if json_mode:
        click.echo(_json.dumps({"status": "success" if result.get("ok") else "error", "data": result}, indent=2))
    else:
        click.echo("Prusa Link diagnostics:")
        for check in result.get("checks", []):
            if not isinstance(check, dict):
                continue
            icon = "✓" if check.get("ok") else ("⚠" if check.get("warn") else "✗")
            click.echo(f"  {icon} {check.get('name')}: {check.get('detail')}")
        if result.get("profile_id"):
            click.echo(f"\nDetected profile: {result['profile_id']}")
        if result.get("file_count") is not None:
            click.echo(f"Files visible: {result['file_count']}")

    if not result.get("ok"):
        sys.exit(1)


@cli.command("doctor-creality")
@click.option("--host", default=None, help="Printer IP/hostname/URL to probe without loading saved config.")
@click.option(
    "--api-key",
    default=None,
    help=(
        "Moonraker API key. Needed only when this computer is outside the "
        "printer's Moonraker trusted_clients list; Moonraker always checks."
    ),
)
@click.option("--model", default=None, help="Printer model hint (e.g. k1_max) for capability guidance.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def doctor_creality(
    ctx: click.Context,
    host: str | None,
    api_key: str | None,
    model: str | None,
    json_mode: bool,
) -> None:
    """Run focused diagnostics for Creality Moonraker and CFS discovery."""
    import json as _json

    if host:
        cfg: dict[str, Any] = {
            "type": "creality",
            "host": host,
            "api_key": api_key,
            "printer_model": model,
        }
    else:
        try:
            cfg = load_printer_config(ctx.obj.get("printer"))
        except ValueError as exc:
            click.echo(format_error(str(exc), code="CONFIG_ERROR", json_mode=json_mode))
            sys.exit(1)
        except Exception as exc:
            click.echo(format_error(str(exc), code="CONFIG_ERROR", json_mode=json_mode))
            sys.exit(1)

        if api_key:
            cfg["api_key"] = api_key
        if model:
            cfg["printer_model"] = model

    if str(cfg.get("type", "")).strip().lower() != "creality":
        click.echo(
            format_error(
                "Active printer is not Creality. Set one with --printer, run: kiln auth --type creality ..., or pass --host.",
                code="WRONG_PRINTER_TYPE",
                json_mode=json_mode,
            )
        )
        sys.exit(1)

    result = _run_creality_diagnostics(cfg)
    if json_mode:
        click.echo(_json.dumps({"status": "success" if result.get("ok") else "error", "data": result}, indent=2))
    else:
        click.echo("Creality Moonraker diagnostics:")
        if result.get("user_message"):
            click.echo(str(result["user_message"]))
        for check in result.get("checks", []):
            if not isinstance(check, dict):
                continue
            icon = "✓" if check.get("ok") else ("⚠" if check.get("warn") else "✗")
            click.echo(f"  {icon} {check.get('name')}: {check.get('detail')}")
        if result.get("resolved_url"):
            click.echo(f"\nResolved Moonraker URL: {result['resolved_url']}")
        if result.get("browser_test_url"):
            click.echo(f"Browser test: {result['browser_test_url']}")
        if result.get("likely_cause"):
            click.echo(f"Likely cause: {result['likely_cause']}")

        model_hint = model or cfg.get("printer_model")
        mapped_model = _map_printer_hint_to_profile_id(str(model_hint or ""))
        if mapped_model in {"k1", "k1_max", "k1c", "k1_se"}:
            click.echo(
                "\nK1-series CFS-C note: stock machines are single-material. "
                "Use CFS-C only after the retrofit hardware, firmware update, "
                "and compatible hotend path are installed."
            )

        cfs = result.get("cfs_status")
        if isinstance(cfs, dict):
            click.echo("\nCFS discovery:")
            click.echo(f"  detected: {bool(cfs.get('detected'))}")
            click.echo(f"  candidate objects: {', '.join(cfs.get('candidate_objects') or []) or 'none'}")
            click.echo(f"  candidate commands: {', '.join(cfs.get('candidate_commands') or []) or 'none'}")
            click.echo(f"  slots: {cfs.get('slot_count') or 'unknown'}")
            click.echo("  active slot control: hardware-unverified/read-only")

        checklist = result.get("connection_checklist") or []
        if checklist and not result.get("ok"):
            click.echo("\nConnection checklist:")
            for item in checklist:
                click.echo(f"  - {item}")

        if result.get("firmware_lockdown_possible"):
            click.echo(
                "\nFirmware/local access note: the printer answered, but not with Moonraker. "
                "Stock firmware on that version may have local Moonraker disabled, locked down, "
                "or exposed on a different port."
            )

        next_steps = result.get("next_steps") or []
        if next_steps:
            click.echo("\nNext steps:")
            for step in next_steps:
                click.echo(f"  - {step}")

    if not result.get("ok"):
        sys.exit(1)


# ---------------------------------------------------------------------------
# Deep network diagnostics for kiln doctor --deep
# ---------------------------------------------------------------------------

# Known router brands that commonly enable device isolation by default.
_ROUTER_ISOLATION_GUIDES: dict[str, str] = {
    "spectrum": (
        "Spectrum: Open the My Spectrum app > Services > Advanced Settings > "
        "turn off 'Security Shield'. Or visit http://192.168.1.1 > "
        "Advanced > Security > disable device isolation."
    ),
    "xfinity": (
        "Xfinity: Open the Xfinity app > More > WiFi > Advanced Security > "
        "turn it OFF.  This blocks device-to-device LAN traffic."
    ),
    "eero": (
        "Eero: Open the eero app > Settings > Network Settings > Advanced > "
        "disable 'Thread' and check that 'Local Network Access' is enabled."
    ),
    "google_wifi": (
        "Google Wifi / Nest Wifi: Open the Google Home app > Wi-Fi > "
        "Settings > Advanced Networking > ensure device isolation / "
        "AP isolation is OFF."
    ),
    "att": (
        "AT&T Gateway: Visit http://192.168.1.254 > Home Network > "
        "Subnets & DHCP > disable 'Public Subnet Only' and 'IP Passthrough'."
    ),
    "verizon": (
        "Verizon Fios: Visit http://192.168.1.1 > Advanced > Network "
        "Settings > ensure 'Client Isolation' is OFF."
    ),
    "tp_link": (
        "TP-Link: Visit the router admin page > Advanced > Wireless > "
        "Wireless Settings > uncheck 'Enable AP Isolation'."
    ),
    "netgear": (
        "Netgear: Visit http://routerlogin.net > Advanced > Wireless > "
        "uncheck 'Enable Wireless Isolation'."
    ),
}


def _deep_network_diagnostics(host: str, printer_cfg: dict) -> list[dict]:
    """Run thorough network diagnostics when the printer is unreachable.

    Tests ICMP reachability, TCP port connectivity, and provides
    actionable guidance based on failure patterns.

    :param host: The printer's saved host.  For the HTTP backends that is a
        URL (``http://octopi.local:5000``); the hostname is taken out of it
        here, and a port the URL names is probed before any default.
    :param printer_cfg: Full printer config dict.
    :returns: List of check dicts for the doctor output.
    """
    import socket
    import subprocess
    from urllib.parse import urlsplit

    checks: list[dict] = []
    printer_type = str(printer_cfg.get("type", "")).strip().lower()

    # A saved HTTP host is a URL; ping and sockets want its hostname.
    parts = urlsplit(host if "//" in host else f"//{host}")
    host = parts.hostname or host
    configured_port = parts.port
    is_https = parts.scheme.lower() == "https"

    # --- 1. ICMP Ping ---
    ping_ok = False
    try:
        result = run_program.run(
            ["ping", "-c", "2", "-W", "2", host],
            capture_output=True,
            text=True,
            timeout=10,
        )
        ping_ok = result.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        pass

    if ping_ok:
        checks.append({"name": "ping", "ok": True, "detail": f"{host} responds to ping"})
    else:
        checks.append(
            {
                "name": "ping",
                "ok": False,
                "detail": (
                    f"{host} does not respond to ping. "
                    "Check: is the printer powered on and connected to WiFi? "
                    "Verify the IP address in the printer's network settings."
                ),
            }
        )
        # No point continuing if we can't even ping.
        return checks

    # --- 2. TCP port scan ---
    # Default ports per printer type.  The port the saved URL names (if
    # any) comes first: it is the one Kiln itself will use.
    from kiln.printers.elegoo import _WS_PORT as _ELEGOO_TCP_PORT

    port_map: dict[str, list[tuple[int, str]]] = {
        "bambu": [
            (8883, "MQTTS (control/status)"),
            (990, "FTPS (file upload)"),
        ],
        "octoprint": [
            (80, "HTTP (OctoPi / reverse proxy)"),
            (5000, "OctoPrint's own port"),
            (443, "HTTPS"),
        ],
        "moonraker": [
            (7125, "Moonraker API"),
            (80, "HTTP"),
        ],
        "duet": [
            (80, "HTTP"),
            (443, "HTTPS"),
        ],
        "creality": [
            (7125, "Moonraker API"),
            (80, "HTTP"),
            (4408, "Moonraker/Fluidd alternate"),
        ],
        "prusalink": [
            (80, "HTTP"),
            (443, "HTTPS"),
        ],
        # The adapter's TCP service port; discovery is UDP and cannot be
        # probed this way.
        "elegoo": [
            (_ELEGOO_TCP_PORT, "SDCP (WebSocket + upload)"),
        ],
    }
    ports_to_check = list(port_map.get(printer_type, [(80, "HTTP"), (443, "HTTPS")]))
    if is_https:
        ports_to_check.sort(key=lambda entry: entry[0] != 443)
    if configured_port is not None:
        ports_to_check = [(configured_port, "the port your saved host names")] + [
            entry for entry in ports_to_check if entry[0] != configured_port
        ]

    any_port_open = False
    all_no_route = True
    for port, label in ports_to_check:
        try:
            sock = socket.create_connection((host, port), timeout=5)
            sock.close()
            checks.append({"name": f"port_{port}", "ok": True, "detail": f"Port {port} ({label}): open"})
            any_port_open = True
            all_no_route = False
        except TimeoutError:
            checks.append(
                {"name": f"port_{port}", "ok": False, "detail": f"Port {port} ({label}): timeout (filtered)"}
            )
            all_no_route = False
        except ConnectionRefusedError:
            checks.append(
                {
                    "name": f"port_{port}",
                    "ok": False,
                    "detail": f"Port {port} ({label}): refused (service not running)",
                }
            )
            all_no_route = False
        except OSError as exc:
            err_str = str(exc)
            checks.append({"name": f"port_{port}", "ok": False, "detail": f"Port {port} ({label}): {err_str}"})

    # --- 3. Diagnosis based on failure pattern ---
    if any_port_open:
        # Some ports work — likely an auth or service issue, not network.
        return checks

    if ping_ok and not any_port_open:
        # Classic pattern: ping works, all TCP blocked.
        if all_no_route:
            diagnosis = (
                "Ping works but all TCP ports return 'No route to host'. "
                "This almost always means your router's firewall or device "
                "isolation is blocking device-to-device traffic."
            )
        else:
            diagnosis = (
                "Ping works but no service ports are reachable. "
                "This may be a router firewall, device isolation, or "
                "the printer's LAN services are not running."
            )

        checks.append({"name": "diagnosis", "ok": False, "detail": diagnosis})

        # Printer-specific advice
        if printer_type == "bambu":
            checks.append(
                {
                    "name": "bambu_lan_check",
                    "ok": False,
                    "detail": (
                        f"{' '.join(backend_for('bambu').first)} The access code "
                        f"is {need_where('bambu', 'access_code')}. If the printer "
                        "has just started, give it a minute to answer. If it "
                        "still does not, switch it off and on, and try again."
                    ),
                }
            )

        # Router-specific guides
        checks.append(
            {
                "name": "router_guide",
                "ok": False,
                "detail": (
                    "Common routers that block device-to-device traffic by default:"
                ),
            }
        )
        for brand, guide in _ROUTER_ISOLATION_GUIDES.items():
            checks.append(
                {
                    "name": f"router_{brand}",
                    "ok": True,
                    "warn": True,
                    "detail": guide,
                }
            )

        # General tips
        checks.append(
            {
                "name": "general_tips",
                "ok": True,
                "warn": True,
                "detail": (
                    "General fixes: (1) Disable AP/client isolation in router settings. "
                    "(2) Ensure printer and computer are on the same subnet/VLAN. "
                    "(3) Try connecting the printer via Ethernet if available. "
                    "(4) Temporarily disable router firewall to test."
                ),
            }
        )

    return checks


@cli.command()
@click.option(
    "--open-sessions",
    type=int,
    default=None,
    help=(
        "How many agent sessions you actually have open. Keeps that many "
        "most-recently-started servers and closes the rest."
    ),
)
@click.option("--yes", "assume_yes", is_flag=True, help="Skip the confirmation prompt.")
@click.option(
    "--force",
    is_flag=True,
    help="Proceed even while a printer has a job in flight (monitoring may stop).",
)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def trim(open_sessions: int | None, assume_yes: bool, force: bool, json_mode: bool) -> None:
    """Close leftover Kiln servers from agent sessions you've closed.

    Every agent session spawns its own background server, and client
    apps don't reliably close them when a session ends.  This closes
    the leftovers.  It never closes this process, and it refuses while
    a printer has a job in flight — closing a server can't stop a
    print, but it can stop the monitoring of one.
    """
    import json as _json

    from kiln.serve_siblings import perform_trim, plan_trim, printing_now

    plan = plan_trim(open_sessions=open_sessions)
    if plan["scanned"] is None:
        click.echo("Kiln can't list the running programs on this operating system.", err=True)
        raise SystemExit(1)

    if not plan["candidates"]:
        if json_mode:
            click.echo(_json.dumps({"trimmed": [], "plan": plan}))
        else:
            click.echo(
                f"All {plan['scanned']} running Kiln server(s) look current — "
                f"nothing to clean up."
            )
        return

    printing = printing_now()
    if printing["active"] and not force:
        msg = (
            f"Not closing anything — a print is in progress: "
            f"{', '.join(printing['active'])}. Closing a server can't stop the "
            f"print itself, but it can stop Kiln monitoring it. Run again once "
            f"it finishes (or --force if you're sure)."
        )
        if json_mode:
            click.echo(_json.dumps({"blocked": True, "printing": printing, "plan": plan}))
        else:
            click.echo(msg, err=True)
        raise SystemExit(1)

    if not json_mode:
        click.echo(f"{len(plan['candidates'])} leftover Kiln server(s) can be closed:")
        for cand in plan["candidates"]:
            click.echo(f"  · {cand['reason']}")
        click.echo(f"Keeping {len(plan['kept'])} (including this session's own).")
        if printing["unknown"]:
            click.echo(
                f"  note: couldn't check {len(printing['unknown'])} printer(s) — "
                f"{'; '.join(printing['unknown'][:3])}"
            )
    if not assume_yes and not click.confirm("Close them?", default=True):
        click.echo("Nothing closed.")
        return

    result = perform_trim(open_sessions=open_sessions, force=force)
    if json_mode:
        click.echo(_json.dumps(result))
    else:
        click.echo(
            f"Closed {len(result['trimmed'])} leftover server(s); "
            f"{len(result['kept'])} kept."
        )
        if result["failed"]:
            click.echo(f"{len(result['failed'])} could not be closed:", err=True)
            for item in result["failed"]:
                click.echo(f"  PID {item['pid']}: {item['error']}", err=True)


def _station_verdicts(adapter: Any) -> tuple[dict[str, Any] | None, dict[str, tuple[bool, str]]]:
    """The model's station record and the gate's verdict for each motion.

    The same ``_station_supports`` every filament and homing door consults,
    asked once per capability, so what ``kiln doctor`` promises is what the
    tools do.  A record is not a capability: eight Bambu models carry one,
    and on six of them every motion refuses by name.
    """
    station: dict[str, Any] | None = None
    try:
        station = adapter.purge_station()
    except Exception as exc:  # noqa: BLE001 -- a lookup fault reads as "no record"
        logger.debug("Purge station lookup failed: %s", exc)
    verdicts: dict[str, tuple[bool, str]] = {}
    for capability in ("purge", "wipe", "park", "home_z", "home_z_on_plate"):
        try:
            ok, why = adapter._station_supports(station, capability)
        except Exception as exc:  # noqa: BLE001 -- a gate fault is a refusal, never a promise
            ok, why = False, f"the motion gate could not be read: {_plain_words.said(exc)}"
        verdicts[capability] = (bool(ok), str(why).rstrip(". "))
    return station, verdicts


def _short_reason(why: str, limit: int = 200) -> str:
    """A refusal reason cut to one doctor line; the tool's own refusal carries it whole."""
    text = " ".join(str(why).split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return cut.rstrip(",;:-") + "…"


def _doctor_feeds_itself(adapter: Any) -> str | None:
    """The filament_handling line of a printer that loads and unloads by
    itself, or that could not say whether it does; ``None`` for any other."""
    from kiln.printers.base import PrinterAdapter, PrinterError

    try:
        if not isinstance(adapter, PrinterAdapter) or not adapter._done_by_the_printer("load"):
            return None
    except PrinterError:
        return "not checked: the printer did not say whether a filament box is on it"
    return (
        "this printer's filament box feeds and cuts its filament by itself — "
        "load, unload, and purge from the printer's own screen"
    )


def _doctor_filament_where(adapter: Any) -> tuple[str, bool]:
    """``(sentence, warn)`` for the filament_handling line: where a purge goes
    and whether the wipe door works, as the gate decides, not as the presence
    of a record suggests."""
    station, verdicts = _station_verdicts(adapter)
    purge_ok, why_purge = verdicts["purge"]
    wipe_ok, why_wipe = verdicts["wipe"]
    model = (station or {}).get("printer_id") or str(getattr(adapter, "_printer_model", "") or "this model")
    screen = "wipe from the printer's own screen"
    # What the wipe costs on this model, as its plan says: a person's
    # plate_clear on every call where the plan presses the plate, and step
    # mode only until someone has run it on a real machine.  Key names
    # only; the reasons are the plan's own words.
    wipe = "wipe_nozzle (kiln filament wipe) runs its wipe-pad pass"
    plan_for = getattr(adapter, "_plan_for", None)
    doc = plan_for("wipe", axes="XY") if wipe_ok and callable(plan_for) else None
    doc = doc if isinstance(doc, dict) else {}
    details = doc.get("details") if isinstance(doc.get("details"), dict) else {}
    contact = details.get("needs_plate_clear")
    if isinstance(contact, str) and contact.strip():
        wipe += (
            " -- only with plate_clear (kiln filament wipe --plate-clear), every time: "
            f"{model} {_short_reason(contact, 160)}"
        )
    if isinstance(doc.get("step_mode_only"), dict):
        wipe += (
            " -- in step mode only (kiln filament wipe --plan, then --step N) until someone has run it "
            "on a real machine; a full run refuses"
        )
    if purge_ok and wipe_ok:
        return f"purge and load park over {model}'s own purge chute; {wipe}", False
    if purge_ok:
        return (
            f"purge and load park over {model}'s own purge chute; wipe_nozzle refuses "
            f"({_short_reason(why_wipe)}) — {screen}"
        ), True
    if wipe_ok:
        return (
            f"purge and load extrude in place on {model} and say so "
            f"({_short_reason(why_purge, 120)}); {wipe}"
        ), False
    return (
        f"no motion Kiln can drive on {model}: purge extrudes in place and says so, and "
        f"wipe_nozzle refuses ({_short_reason(why_wipe)}) — {screen}"
    ), True


def _doctor_homing_how(adapter: Any) -> tuple[str, bool]:
    """``(detail, warn)`` for the homing line -- home_axes AND park_head, each as
    the gate decides for this model, or the firmware's own routine where the
    backend has no vendor sequence."""
    from kiln.printers.base import PrinterAdapter

    jog = "use the screen's jog controls, Z up first (its Home button descends the nozzle)"
    if not adapter.capabilities.can_send_gcode:
        return f"home_axes (kiln home) and park_head (kiln park): not available on this backend — {jog}", True
    if type(adapter)._home_axes_impl is PrinterAdapter._home_axes_impl:
        # No vendor sequence on this backend: the firmware's own routine,
        # gated by the catalog's motion record for the declared model.
        confirms = (
            " and confirms it from the firmware's homed flags"
            if type(adapter)._read_homed_axes is not PrinterAdapter._read_homed_axes
            else "; reported as accepted (this firmware does not report a homed flag)"
        )
        motion = None
        try:
            motion = adapter.motion_facts()
        except Exception as exc:  # noqa: BLE001 -- doctor reports, never crashes
            logger.debug("Motion facts lookup failed: %s", exc)
        if motion is None:
            declared = str(adapter.declared_printer_model() or "").strip()
            return (
                (f"home_axes (kiln home) and park_head (kiln park): no motion record for printer_model "
                 f"{declared!r}" if declared
                 else "home_axes (kiln home) and park_head (kiln park): no printer_model is declared for this printer")
                + " -- home Z and park refuse until one names a catalog row (run `kiln setup`, or set "
                "printer_model in config.yaml); home X/Y works"
            ), True
        read = motion.machine_read_fields
        machine = f" (read off this machine itself: {', '.join(read)})" if read else ""
        no_channel = ""
        if not read and motion.needs_machine_fill() and (
            type(adapter)._read_machine_motion_source is PrinterAdapter._read_machine_motion_source
            and getattr(adapter, "get_printer_config", None) is None
        ):
            # The row has blanks a machine could fill, and Kiln has no reader
            # for this backend's firmware (OctoPrint's REST API relays commands
            # one way; Prusa Link and the Elegoo protocol carry no reply
            # channel; RepRapFirmware's object model is not read yet).
            no_channel = ("; the record's blanks stay the catalog's -- Kiln has no reader for this "
                          "backend's own firmware reports")
        if motion.z_home_descends_onto_plate:
            return (
                f"home_axes (kiln home): hands the job to the firmware's own homing routine{confirms}; "
                f"the catalog record for {motion.printer_id}{machine} says Z homes by {motion.describe_z_home()}, "
                "so home Z asks for plate_clear first (kiln home --plate-clear) and park_head (kiln park) "
                f"homes X and Y only, Z untouched{no_channel}"
            ), False
        return (
            f"home_axes (kiln home): hands the job to the firmware's own homing routine{confirms}; "
            f"the catalog record for {motion.printer_id}{machine} says Z homes by {motion.describe_z_home()}, "
            f"so home Z runs unasked and park_head (kiln park) is the firmware's own full home{no_channel}"
        ), False
    station, verdicts = _station_verdicts(adapter)
    park_ok, why_park = verdicts["park"]
    z_ok, why_z = verdicts["home_z"]
    on_plate_ok, _ = verdicts["home_z_on_plate"]
    model = (station or {}).get("printer_id") or str(getattr(adapter, "_printer_model", "") or "this model")
    if not park_ok:
        return (
            f"home_axes (kiln home) and park_head (kiln park): no verified motion sequence for "
            f"{model} ({_short_reason(why_park)}); both refuse — {jog}"
        ), True
    park = (
        f"park_head (kiln park) is the same sequence without the Z touch -- raise, home X, "
        f"off-plate spot over {model}'s own purge chute"
    )
    if z_ok:
        return (
            f"home_axes (kiln home): runs {model}'s own start-sequence homing (raise first, X, "
            f"then Z the machine's own way, off the plate) and parks over the chute; {park}"
        ), False
    if on_plate_ok:
        return (
            f"home_axes (kiln home): homes X and Y and parks on {model}'s own figures; its Z home "
            "presses the nozzle onto the PLATE, so home_axes runs it only with plate_clear "
            f"(kiln home --plate-clear) after you have looked; {park}"
        ), True
    return (
        f"home_axes (kiln home): homes X and Y and parks on {model}'s own figures; home Z refuses "
        f"({_short_reason(why_z)}) — home Z from the screen only once you have seen the plate is "
        f"clear; {park}"
    ), True


def _failed_checks(report: dict[str, Any], otherwise: str) -> str:
    """The checks a connection report failed, by name, or *otherwise* when it names none."""
    failed = [
        c.get("name", "unknown")
        for c in report.get("checks", [])
        if isinstance(c, dict) and not c.get("ok", False) and not c.get("warn", False)
    ]
    return ", ".join(failed) or otherwise


def _diagnostics_failed(*reports: dict[str, Any] | None) -> bool:
    """Whether any connection report given says the printer did not answer."""
    return any(r is not None and not r.get("ok", False) for r in reports)


def _auth_added_offer(name: str, data: dict[str, Any], *, state: Any) -> list[str]:
    """``kiln auth``'s side of :func:`kiln.printer_added.after_added`, for a
    printer that answered with *state*: the offer goes into *data* as
    ``learn``, and comes back as the lines a person reads (the offer, then
    what a yes is told).  Never raises."""
    try:
        from kiln.printer_added import LEARN_KEY, after_added

        if not getattr(state, "connected", False):
            return []
        adapter = _make_adapter(saved_printer_config(name))
        learn = after_added(adapter, name, state=state, ask_status=False).get(LEARN_KEY)
        if not learn:
            return []
        data[LEARN_KEY] = learn
        said = learn.get("said") if isinstance(learn.get("said"), dict) else {}
        return [line for line in (learn.get("sentence"), said.get("yes_here")) if isinstance(line, str) and line]
    except Exception as exc:  # noqa: BLE001 -- the save succeeded; an offer must not undo it
        logger.debug("offer after auth skipped: %s", exc)
        return []


def _doctor_learn(adapter: Any, check: dict[str, Any], gaps: tuple[str, ...]) -> dict[str, Any]:
    """A checkup line that warns about *gaps* carries the one offer of a
    lesson that can teach them (:func:`kiln.bench.offer_for`), when there is
    one; otherwise the line is returned as it was."""
    if not check.get("warn"):
        return check
    try:
        from kiln.bench import offer_for

        found = offer_for(adapter, list(gaps), "setup_check")
    except Exception:  # noqa: BLE001 -- an offer never fails a checkup
        found = None
    if found:
        check = {**check, "learn": found, "detail": f"{check['detail']} -- {found['sentence']}"}
    return check


def _doctor_camera_check(printer: str, adapter: Any) -> dict[str, Any] | None:
    """The doctor's ``camera`` line for *adapter*, or ``None`` when its camera needs no add-on.

    Asks the adapter already built for the checkup; nothing is connected to.
    """
    from kiln import camera_addon

    try:
        uses_addon = adapter.camera_needs_addon() is True
    except Exception:  # noqa: BLE001 -- an adapter that cannot say is not nudged
        return None
    if not uses_addon:
        return None
    health = camera_addon.health()
    if health["installed"]:
        return {"name": "camera", "ok": True, "detail": camera_addon.WORDS["doctor_ready"], "source": health["source"]}
    if not camera_addon.waits_for_person():
        return {"name": "camera", "ok": True, "detail": camera_addon.WORDS["doctor_by_itself"].format(printer=printer)}
    command = camera_addon.block(printer_name=printer, moment="health")["command"]
    return {
        "name": "camera",
        "ok": True,
        "warn": True,
        "detail": camera_addon.WORDS["doctor_needed"].format(printer=printer, command=command),
        "command": command,
    }


@cli.command()
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.option("--deep", is_flag=True, help="Run deep network diagnostics when printer is unreachable.")
@click.option(
    "--bug-report",
    is_flag=True,
    help=(
        "Copy the checkup as a bug report, with network addresses, keys and your user name "
        "taken out, and open Kiln's support page to send it. Nothing is sent for you."
    ),
)
@click.pass_context
def verify(ctx: click.Context, json_mode: bool, deep: bool, bug_report: bool) -> None:
    """Run pre-flight system checks to verify Kiln is ready to use."""
    import json as _json
    import platform

    checks: list[dict] = []

    # 1. Python version
    vi = sys.version_info
    ok = vi >= (3, 10)
    checks.append(
        {
            "name": "python",
            "ok": ok,
            "detail": f"{vi.major}.{vi.minor}.{vi.micro}",
        }
    )

    # 2. Kiln importable
    try:
        import kiln as _kiln

        ver = getattr(_kiln, "__version__", "unknown")
        checks.append({"name": "kiln", "ok": True, "detail": f"v{ver}"})
    except ImportError as exc:
        checks.append({"name": "kiln", "ok": False, "detail": str(exc)})
    except Exception as exc:
        checks.append({"name": "kiln", "ok": False, "detail": str(exc)})

    # 3. Slicer available
    try:
        checks.append(_slicer_check())
    except Exception as exc:
        checks.append({"name": "slicer", "ok": False, "detail": str(exc)})

    # 4. Serve-process pile-up — servers accumulated from closed MCP
    # sessions.  Shared detector (kiln.serve_siblings), same numbers
    # the health_check / kiln_health / get_started tools report.
    try:
        from kiln.serve_siblings import check_serve_siblings

        _siblings = check_serve_siblings()
        if _siblings["count"] is None:
            checks.append(
                {
                    "name": "serve_processes",
                    "ok": True,
                    "detail": "process scan unavailable on this platform",
                }
            )
        else:
            checks.append(
                {
                    "name": "serve_processes",
                    "ok": _siblings["warning"] is None,
                    "detail": (
                        _siblings["warning"]
                        or f"{_siblings['count']} running (normal: one per open MCP session)"
                    ),
                }
            )
    except Exception as exc:
        checks.append({"name": "serve_processes", "ok": True, "detail": f"check skipped: {exc}"})

    # 4a. Print preview gate — every door that can start a print, read out
    # of the source (kiln.print_doors), and whether each one reaches a
    # clearing helper.  Not a hand list: a start path added anywhere in the
    # tools, the pipelines or this CLI shows up here on its own.
    try:
        from kiln.print_doors import summarize as _summarize_print_doors

        _doors_ok, _doors_line = _summarize_print_doors()
        checks.append({"name": "print_preview_gate", "ok": _doors_ok, "detail": _doors_line})
    except Exception as exc:
        checks.append({"name": "print_preview_gate", "ok": False, "detail": f"walk failed: {exc}"})

    # 4a-bis. Standing consent windows — inside one, prints start without
    # asking.  Informational (never a failed check): a person running
    # doctor should see what they, or their agent's dialog, left open.
    try:
        from kiln import consent_windows as _cw

        _live = [_cw.describe(w) for w in _cw.standing_now()]
        checks.append({
            "name": "standing_consent_windows",
            "ok": True,
            "detail": (
                "; ".join(f"{w['id']} {w['summary']} via {w['opened_via']}" for w in _live)
                + " — prints there start without asking; close with `kiln consent revoke <id>`"
                if _live
                else "none open: every print asks you"
            ),
        })
    except Exception as exc:
        checks.append({"name": "standing_consent_windows", "ok": True, "detail": f"check skipped: {exc}"})

    # 4a-ter. The doors a yes can come through on this install.  Informational:
    # a person should know, before a print is refused, whether a code will
    # appear on this screen when their app cannot draw the dialog.
    try:
        from kiln import screen_code as _sc

        _switched_off = os.environ.get("KILN_SCREEN_CODE", "").strip().lower() in ("0", "false", "off", "no")
        if _switched_off:
            _code_line = "the code banner is switched off here (KILN_SCREEN_CODE=0); "
        elif _sc.screen_available():
            _code_line = "a code shown on this screen when it cannot"
            _kiln = _sc.kiln_notifications()
            if _kiln == _sc.KILN_ALLOWED:
                _code_line += ", as Kiln"
            elif _kiln == _sc.KILN_OFF:
                _code_line += " (notifications from Kiln are off: System Settings, Notifications, Kiln)"
            elif _kiln == _sc.KILN_NOT_ASKED:
                _code_line += " (Kiln asks to send notifications the first time)"
            _code_line += "; "
        else:
            _code_line = "no screen here, so no code can be shown; "
        checks.append({
            "name": "approval_doors",
            "ok": True,
            "detail": "the app's dialog when it draws one; " + _code_line + "`kiln print <file>` at this terminal",
        })
    except Exception as exc:
        checks.append({"name": "approval_doors", "ok": True, "detail": f"check skipped: {exc}"})

    # 4b. Printer connection slots — who on this machine is actually holding
    # one.  Separate from the process count above because they answer
    # different questions: a server that never touched the printer holds no
    # slot, and a Bambu locks out the next caller once its few slots are
    # taken.  Without this the symptom (a timeout) is indistinguishable from
    # a powered-off printer, and the user power-cycles a healthy machine.
    try:
        from kiln.serve_siblings import printer_slot_report

        _slots = printer_slot_report()
        if not _slots["checked"]:
            pass  # no slot-rationing printer configured, or no way to scan
        elif _slots["warning"]:
            _pids = ", ".join(
                str(p) for r in _slots["hosts"] for p in r["pids"]
            )
            checks.append(
                {
                    "name": "printer_connections",
                    "ok": False,
                    "detail": f"{_slots['warning']} (PIDs {_pids})",
                }
            )
        else:
            _detail = ", ".join(
                f"{r['total']} local connection(s) to {r['host']}"
                for r in _slots["hosts"]
            )
            checks.append(
                {"name": "printer_connections", "ok": True, "detail": _detail}
            )
    except Exception as exc:
        checks.append(
            {"name": "printer_connections", "ok": True, "detail": f"check skipped: {exc}"}
        )

    # 5. Config / printers configured
    printer_cfg = None
    try:
        printer_name = ctx.obj.get("printer")
        printer_cfg = load_printer_config(printer_name)
        name_label = printer_cfg.get("name") or printer_name or "default"
        checks.append(
            {
                "name": "config",
                "ok": True,
                "detail": f"printer '{name_label}' configured",
            }
        )
    except ValueError as exc:
        checks.append({"name": "config", "ok": False, "detail": str(exc)})
    except Exception as exc:
        checks.append({"name": "config", "ok": False, "detail": str(exc)})
    # A printer saved under the word "default" beside the active printer, or
    # one Kiln gave a name of its own (kiln.saved_as_default, the one reader).
    from kiln.saved_as_default import listing as _default_word_listing

    for _note in _default_word_listing("terminal")["notes"]:
        checks.append({"name": "printer_names", "ok": True, "warn": True, "detail": _note})

    # 5b. Printer names: a saved name holding a printer's address or serial
    # goes wherever the name goes.  A checkup says so on every run.
    try:
        from kiln.printer_names import saved_advice

        for saved in _list_printers():
            note = saved_advice(str(saved.get("name") or ""))
            if note:
                checks.append({"name": "printer_name", "ok": True, "warn": True, "detail": note["sentence"]})
    except Exception as exc:  # noqa: BLE001 -- a name is never worth failing a checkup
        logger.debug("printer name check skipped: %s", exc)

    # 5c. A printer sliced for more than one nozzle: is its maker's slicer
    #     here, new enough to use them all?  Said every run, reachable or not.
    if printer_cfg and printer_cfg.get("printer_model"):
        try:
            from kiln._pro_nozzle_bridge import consult_recorded_nozzle
            from kiln.maker_slicer_notes import doctor_row

            _fitted = consult_recorded_nozzle(str(name_label)).get("positions")
            _nozzles_row = doctor_row(printer_cfg.get("printer_model"), positions=_fitted)
            if _nozzles_row is not None:
                checks.append(_nozzles_row)
        except Exception as exc:  # noqa: BLE001 -- a row is never worth failing a checkup
            logger.debug("nozzle slicer check skipped: %s", exc)

    # 6. Printer reachable (use adapter with auth, not raw HTTP)
    verify_adapter = None
    if printer_cfg:
        host = printer_cfg.get("host", "")
        if host:
            try:
                adapter = _make_adapter(printer_cfg)
                verify_adapter = adapter
                state = adapter.get_state()
                if state.connected:
                    checks.append({"name": "printer_reachable", "ok": True, "detail": f"{host} ({state.state.value})"})
                else:
                    checks.append({"name": "printer_reachable", "ok": False, "detail": f"{host} (offline)"})
            except Exception as exc:
                logger.debug("Printer reachability check failed for %s: %s", host, exc)
                why = _engaged_elsewhere(exc)
                checks.append(
                    {
                        "name": "printer_reachable",
                        # The rule not letting Kiln look is not a fault of this printer.
                        "ok": why is not None,
                        "detail": f"not checked: {why}" if why else f"cannot reach {host}: {exc}",
                    }
                )

        # 6b. Printer identity — does every source agree what this machine is?
        #
        # The config-declared model sets the temperature ceilings and
        # bed-fit checks, so a disagreement fails the run (not a warning):
        # otherwise the wrong limits would apply silently.
        if verify_adapter is not None:
            try:
                from kiln.community_autofire import (
                    detect_identity_conflict,
                    resolve_adapter_model,
                )
                from kiln.printer_model_check import statement_line

                conflict = detect_identity_conflict(verify_adapter)
                settled = statement_line(verify_adapter, str(printer_cfg.get("name") or ctx.obj.get("printer") or ""))
                if conflict is not None and settled is not None:
                    checks.append({"name": "printer_model", "ok": True, "warn": True, "detail": settled})
                elif conflict is not None:
                    checks.append(
                        {
                            "name": "printer_model",
                            "ok": False,
                            "detail": conflict.describe(),
                            "claims": dict(conflict.claims),
                        }
                    )
                else:
                    model = resolve_adapter_model(verify_adapter)
                    if model:
                        checks.append(
                            {"name": "printer_model", "ok": True, "detail": model}
                        )
                    else:
                        checks.append(
                            {
                                "name": "printer_model",
                                "ok": True,
                                "warn": True,
                                "detail": (
                                    "not set and not self-reported — model-specific "
                                    "checks (temperature limits, bed fit) fall back to "
                                    "defaults. " + CLI_REMEDY
                                ),
                            }
                        )
            except Exception as exc:
                logger.debug("Printer identity check failed: %s", exc)

        # 6c. Filament handling — can Kiln load / unload / purge on this
        #     backend?  Reported either way so the capability is
        #     DISCOVERABLE: a user with a clogged hotend learns here that
        #     purge_filament exists (and reports the printer's own fault
        #     code) instead of working the touchscreen while Kiln watches.
        if verify_adapter is not None:
            try:
                if by_itself := _doctor_feeds_itself(verify_adapter):
                    checks.append({"name": "filament_handling", "ok": True, "warn": True, "detail": by_itself})
                elif verify_adapter.capabilities.can_handle_filament:
                    # Where the purge goes, and whether the wipe door works,
                    # both hang on the motion gate's verdict for the declared
                    # model -- the same _station_supports the tools consult,
                    # never the bare presence of a record.  Reported here so
                    # a user learns BEFORE a purge whether it will park over
                    # the chute or extrude in place, and whether wipe_nozzle
                    # will run or refuse.
                    where, warn = _doctor_filament_where(verify_adapter)
                    checks.append(_doctor_learn(verify_adapter, {
                        "name": "filament_handling",
                        "ok": True,
                        "warn": warn,
                        "detail": (
                            "load / unload / purge available "
                            "(kiln filament …, or the load_filament / "
                            f"unload_filament / purge_filament tools); {where}"
                        ),
                    }, ("wipe", "purge")))
                else:
                    checks.append({
                        "name": "filament_handling",
                        "ok": True,
                        "warn": True,
                        "detail": (
                            f"not available on the {verify_adapter.name} backend — "
                            "load, unload, and purge from the printer's own screen"
                        ),
                    })
            except Exception as exc:
                logger.debug("Filament handling check failed: %s", exc)
                checks.append(
                    {
                        "name": "printer_model",
                        "ok": True,
                        "detail": f"check skipped: {exc}",
                    }
                )

            # 6d. Homing — the Home button, from Kiln.  Reported so a user
            #     learns BEFORE pressing it whether this model runs its own
            #     vendor sequence, sends a generic G28, or refuses -- as the
            #     motion gate decides, so doctor never promises a home or a
            #     park the tool refuses.
            try:
                detail, warn = _doctor_homing_how(verify_adapter)
                checks.append(_doctor_learn(
                    verify_adapter, {"name": "homing", "ok": True, "warn": warn, "detail": detail}, ("home", "park"),
                ))
            except Exception as exc:
                logger.debug("Homing check failed: %s", exc)

            # 6d'. Repair guides -- can Kiln walk this model through its
            #      maker's own maintenance procedures?  Reported either way so
            #      the door is DISCOVERABLE: "N guides Kiln can step through"
            #      where kiln-pro has them, the maker's own maintenance index
            #      where public Kiln knows one, and the honest "your maker
            #      publishes no guide Kiln can step through" otherwise.  Reads
            #      the same bridge the tool reads, so doctor never promises a
            #      walkthrough the tool would not serve.
            try:
                from kiln.plugins.repair_guide_tools import coverage_line as _repair_coverage_line

                declared_model = str(verify_adapter.declared_printer_model() or "").strip()
                mapped_model = ""
                if declared_model:
                    from kiln.printer_profile_ids import map_printer_hint_to_profile_id

                    mapped_model = map_printer_hint_to_profile_id(declared_model) or declared_model
                detail, warn = _repair_coverage_line(mapped_model)
                checks.append({"name": "repair_guides", "ok": True, "warn": warn, "detail": detail})
            except Exception as exc:
                logger.debug("Repair guide coverage check failed: %s", exc)

            # 6e. The plate record -- what Kiln knows is on the build plate.
            #     Home and park cross the head's row a vendor raise above the
            #     plate; a recorded part taller than that makes both refuse.
            #     Reported so the person sees the record BEFORE a refusal.
            try:
                from kiln.plate_state import plate_occupancy, raise_clearance_mm

                plate = plate_occupancy(verify_adapter)
                clearance = None
                with contextlib.suppress(Exception):
                    clearance = raise_clearance_mm(verify_adapter.purge_station())
                if clearance is None and callable(getattr(verify_adapter, "_plan_for", None)):
                    # No local record: the served park plan carries the raise.
                    with contextlib.suppress(Exception):
                        doc = verify_adapter._plan_for("park", axes="XY") or {}
                        raw = doc.get("raise_clearance_mm")
                        clearance = float(raw) if isinstance(raw, (int, float)) else None
                if plate.occupied:
                    height = plate.job.max_z_mm if plate.job else None
                    if clearance is not None and height is not None and height >= clearance:
                        verdict = (f"; taller than the {clearance:g} mm raise, so home and park "
                                   "refuse until `kiln plate clear`")
                    elif height is None:
                        verdict = "; height unknown, so home and park say the row is crossed low"
                    else:
                        verdict = f"; below the {clearance:g} mm raise" if clearance is not None else ""
                    detail = f"occupied: {plate.describe()}{verdict}"
                    warn = True
                elif plate.clear:
                    detail = (f"clear: {plate.describe()}; stays clear until the next print starts, "
                              "so home and park stop asking about the row (a Z home onto the plate "
                              "still asks every time)")
                    warn = False
                else:
                    detail = ("unknown: Kiln has no record of what is on the plate; home and park say "
                              "the row is crossed low, `kiln plate clear` answers that once; a Z home "
                              "that presses the nozzle onto the plate asks every time")
                    warn = False
                checks.append({"name": "plate", "ok": True, "warn": warn, "detail": detail})
            except Exception as exc:
                logger.debug("Plate record check failed: %s", exc)

            # 6f. Camera -- whether this printer's camera waits on the free
            #     camera add-on, said before anyone asks for a picture, with
            #     the command that adds it.  Silent for a camera that needs none.
            try:
                camera = _doctor_camera_check(printer_name or "Your printer", verify_adapter)
                if camera is not None:
                    checks.append(camera)
            except Exception as exc:  # noqa: BLE001 -- a camera line never fails a checkup
                logger.debug("Camera add-on check failed: %s", exc)

        # Prusa-specific diagnostics for first-run clarity.
        if str(printer_cfg.get("type", "")).strip().lower() == "prusalink":
            try:
                prusa_diag = _run_prusa_diagnostics(printer_cfg)
                checks.append(
                    {
                        "name": "prusa_storage",
                        "ok": bool(prusa_diag.get("ok")),
                        "detail": (f"roots checked: usb/local; files={prusa_diag.get('file_count')}"),
                    }
                )
                if prusa_diag.get("profile_id"):
                    checks.append(
                        {
                            "name": "prusa_model",
                            "ok": True,
                            "detail": f"detected profile {prusa_diag.get('profile_id')}",
                        }
                    )
            except Exception as exc:
                logger.debug("Prusa verify diagnostics failed: %s", exc)
                checks.append(
                    {
                        "name": "prusa_storage",
                        "ok": False,
                        "detail": str(exc),
                    }
                )
        elif str(printer_cfg.get("type", "")).strip().lower() == "creality":
            try:
                creality_diag = _run_creality_diagnostics(printer_cfg)
                detail = str(creality_diag.get("resolved_url") or printer_cfg.get("host", ""))
                if creality_diag.get("klippy_state"):
                    detail += f" (klippy_state={creality_diag.get('klippy_state')})"
                checks.append(
                    {
                        "name": "creality_moonraker",
                        "ok": bool(creality_diag.get("ok")),
                        "detail": detail,
                    }
                )
                cfs = creality_diag.get("cfs_status")
                if isinstance(cfs, dict):
                    checks.append(
                        {
                            "name": "creality_cfs",
                            "ok": True,
                            "warn": bool(cfs.get("hardware_unverified", True)),
                            "detail": (
                                f"detected={bool(cfs.get('detected'))}; "
                                "active slot control hardware-unverified"
                            ),
                        }
                    )
            except Exception as exc:
                logger.debug("Creality verify diagnostics failed: %s", exc)
                checks.append(
                    {
                        "name": "creality_moonraker",
                        "ok": False,
                        "detail": str(exc),
                    }
                )
    else:
        checks.append(
            {
                "name": "printer_reachable",
                "ok": False,
                "detail": "skipped (no printer configured)",
            }
        )

    # 5b. Deep network diagnostics (only when --deep)
    if deep and printer_cfg:
        host = printer_cfg.get("host", "")
        if host:
            checks.extend(_deep_network_diagnostics(host, printer_cfg))
    elif deep and not printer_cfg:
        checks.append(
            {
                "name": "deep_diag",
                "ok": False,
                "detail": "skipped (no printer configured — run kiln auth first)",
            }
        )

    # 7. OpenSCAD — required for local OpenSCAD-native design (Kiln's default
    #    "make" path), at the development-snapshot version or newer.  Reported
    #    and version-checked (never labeled "optional"); the copy reported is
    #    the one every make uses (kiln.openscad_setup).
    from kiln.openscad_setup import OpenSCADNotFound, auto_install_allowed, describe, find_openscad, min_year

    _scad_later = (
        "Kiln sets up its own current copy the next time it needs one, or now with: kiln install-openscad"
        if auto_install_allowed()
        else "Upgrade: kiln install-openscad"
    )
    try:
        _scad = find_openscad()
    except OpenSCADNotFound as _scad_missing:
        _scad = None
        _scad_tried = "; ".join(f"{path} ({why})" for path, why in _scad_missing.tried)
    if _scad is not None:
        _passed = "; ".join(f"{path} ({why})" for path, why in _scad.others if why)
        _passed = f" Passed over: {_passed}." if _passed else ""
        if _scad.will_do and _scad.year:
            checks.append({
                "name": "openscad",
                "ok": True,
                "detail": f"{describe(_scad)} (current).{_passed}",
            })
        elif not _scad.will_do:
            checks.append({
                "name": "openscad",
                "ok": True,
                "warn": True,
                "detail": f"{_scad.problem()}. {_scad_later}.{_passed}",
            })
        else:
            checks.append({
                "name": "openscad",
                "ok": True,
                "warn": True,
                "detail": (
                    f"{_scad.path} (version unverified; Kiln needs a {min_year()} or newer build)"
                ),
            })
    else:
        checks.append({
            "name": "openscad",
            "ok": True,
            "warn": True,
            "detail": (
                "not found. REQUIRED for designing locally (Kiln's default make path). "
                + (f"Copies that won't run: {_scad_tried}. " if _scad_tried else "")
                + (
                    "Kiln sets up its own copy the first time it designs a part, or now with: kiln install-openscad"
                    if auto_install_allowed()
                    else "Install the current build: kiln install-openscad"
                )
            ),
        })

    # 6b. STEP converter — OPTIONAL, unlike OpenSCAD above.  Deliberately
    #     never warns when absent: most users never open a STEP file, and a
    #     doctor that cries about something you don't need teaches people to
    #     ignore it.  It reports either way so the capability is DISCOVERABLE
    #     — a user who has CAD files learns the one command here instead of
    #     finding out only when an import fails.
    try:
        from kiln.step_import import INSTALL_COMMAND, check_step_support

        _step_info = check_step_support()
        if _step_info["any_available"]:
            _step_backend = next(
                (n for n, b in sorted(
                    _step_info["backends"].items(),
                    key=lambda kv: kv[1].get("priority", 99),
                ) if b.get("available")),
                "unknown",
            )
            checks.append({
                "name": "step-import",
                "ok": True,
                "detail": f"STEP/STP CAD files supported (via {_step_backend})",
            })
        else:
            checks.append({
                "name": "step-import",
                "ok": True,
                "detail": (
                    "not installed — optional, only needed to open STEP/STP CAD "
                    f"files. Add it any time: {INSTALL_COMMAND}"
                ),
            })
    except Exception as _step_exc:  # noqa: BLE001 — never break doctor
        # Report the broken probe rather than omitting the line.  Silently
        # dropping a check from the one command whose job is revealing
        # problems is the worst possible failure mode for it.
        checks.append({
            "name": "step-import",
            "ok": True,
            "warn": True,
            "detail": f"could not check STEP support ({type(_step_exc).__name__})",
        })

    # 8. SQLite opens (not merely writable — see _database_check)
    checks.append(_database_check())

    # 8b. Did the MCP server last fail to start?  A startup crash happens
    # before any tool exists to report it, so the server leaves a
    # breadcrumb behind and this is where a stuck user finds it.  Absent
    # on a machine that has never had one — silence beats reassurance.
    _startup = _last_startup_failure_check()
    if _startup is not None:
        checks.append(_startup)

    # 8c. The way out to Kiln's servers, over the bridge's own connection.
    try:
        from kiln.bridge_client import web_connection_check

        _web = web_connection_check()
        if _web is not None:
            checks.append(_web)
    except Exception as exc:  # noqa: BLE001 -- one line must not stop the checkup
        logger.debug("web connection check skipped: %s", exc)

    # 9. WSL 2 detection
    wsl = False
    if sys.platform == "linux":
        try:
            release = platform.uname().release.lower()
            if "microsoft" in release or "wsl" in release:
                wsl = True
        except Exception as exc:
            logger.debug("WSL detection failed in diag checks: %s", exc)
    if wsl:
        checks.append(
            {
                "name": "wsl",
                "ok": True,
                "warn": True,
                "detail": "WSL 2 detected — mDNS discovery will not work, use explicit IPs",
            }
        )

    # --- Output ---
    report = None
    if bug_report:
        from kiln import __version__ as kiln_version
        from kiln.cli import doctor_report

        report = doctor_report.build_report(checks, kiln_version=kiln_version)
    if json_mode:
        payload: dict = {"status": "ok", "checks": checks}
        if report is not None:
            # A script asked: the report rides in the JSON; no clipboard, no browser.
            payload["bug_report"] = {"text": report, "send_at": doctor_report.SUPPORT_URL}
        click.echo(_json.dumps(payload, indent=2))
    else:
        for c in checks:
            label = c["name"].replace("_", " ").title()
            if c.get("warn"):
                click.echo(f"  ⚠ {label}: {c['detail']}")
            elif c["ok"]:
                click.echo(f"  ✓ {label}: {c['detail']}")
            else:
                click.echo(f"  ✗ {label}: {c['detail']}")

        passed = sum(1 for c in checks if c["ok"])
        total = len(checks)
        warned = sum(1 for c in checks if c.get("warn"))
        with_warnings = f", {warned} with a warning" if warned else ""
        click.echo(f"\n  {passed}/{total} checks passed{with_warnings}.")

        if report is not None:
            copied, opened = doctor_report.hand_over(report)
            for line in doctor_report.words(report, copied=copied, opened=opened):
                click.echo(line)

        if any(not c["ok"] for c in checks):
            sys.exit(1)


# ``kiln doctor`` is an alias for ``kiln verify``.
cli.add_command(verify, name="doctor")


# ---------------------------------------------------------------------------
# upgrade
# ---------------------------------------------------------------------------


def _license_manager_or_none():
    """kiln-pro's license manager, or ``None`` on an install without it.

    Either way a plan comes from the Kiln account this machine is signed in
    to (license keys are retired); without the manager the commands below
    ask the account directly.
    """
    try:
        from kiln.licensing import get_license_manager
    except ImportError:
        return None
    return get_license_manager()


def _account_plan_summary() -> dict:
    """The signed-in account's plan, asked of the account now."""
    from kiln.account_plan import refresh_plan
    from kiln.auth_session import _read_tokens, session_rejected

    stored = _read_tokens()
    signed_in = bool(str(stored.get("access_token") or "").strip())
    return {
        "tier": refresh_plan().value,
        "source": "account" if signed_in else "none",
        "signed_in": signed_in and not session_rejected(stored),
        "email": str(stored.get("email") or "") if signed_in else "",
    }


def _echo_account_plan(json_mode: bool, *, title: str = "Kiln plan") -> None:
    """Print the plan of the signed-in account (an install without kiln-pro)."""
    from kiln.tiers_and_terms import plan_offer, upgrade_link

    data = _account_plan_summary()
    offer = plan_offer("pro", "Everything Kiln adds on a paid plan") if data["tier"] == "free" else None
    if offer is not None and not offer.sells:
        # A paid plan this machine could not confirm, or a sign-in the server
        # refused: the step that brings it back, never the plans.
        data["plan_note"] = offer.words
    if json_mode:
        import json as _json

        click.echo(_json.dumps({"success": True, **data}, indent=2))
        return
    click.echo(f"\n  {title}")
    click.echo("  " + "─" * len(title))
    click.echo(f"  Plan:    {data['tier'].title()}")
    if data["signed_in"]:
        click.echo(f"  Account: {data['email'] or 'signed in'}")
    elif data["source"] == "account":
        click.echo("  Account: the sign-in on this machine has expired")
        click.echo("\n  Run `kiln signin` to sign back in.")
        return
    else:
        click.echo("  Account: not signed in")
    if data.get("plan_note"):
        click.echo(f"\n  {data['plan_note']}")
    elif data["tier"] == "free":
        if not data["signed_in"]:
            click.echo("\n  Already subscribed?  Run `kiln signin` to connect this machine.")
        click.echo(f"  See the plans:       {upgrade_link(src='cli')}")


@cli.command()
@click.option("--key", "-k", default=None, hidden=True, help="Retired; kept so older scripts get the way in.")
@click.option("--session", "-s", default=None, hidden=True, help="Retired; kept so older scripts get the way in.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def upgrade(ctx: click.Context, key: str | None, session: str | None, json_mode: bool) -> None:
    """Show your Kiln plan, and where to change it.

    A plan reaches this machine through the Kiln account it is signed in to.
    License keys are retired, so ``--key`` and ``--session`` activate
    nothing: they print the sign-in steps instead.
    """
    if key or session:
        from kiln.auth_session import LICENSE_KEYS_RETIRED

        click.echo(format_error(LICENSE_KEYS_RETIRED, code="SIGN_IN_INSTEAD", json_mode=json_mode))
        sys.exit(1)
    mgr = _license_manager_or_none()
    if mgr is None:
        _echo_account_plan(json_mode)
        return
    from kiln.licensing import LicenseTier

    info = mgr.get_info()
    data = info.to_dict()
    if json_mode:
        import json as _json

        click.echo(_json.dumps({"success": True, **data}, indent=2))
        return
    click.echo("\n  Kiln License")
    click.echo("  ────────────")
    click.echo(f"  Tier:   {info.tier.value.title()}")
    click.echo(f"  Source: {info.source}")
    if info.tier == LicenseTier.FREE:
        from kiln.skill_manifest import pro_tier_line

        click.echo(f"\n  Kiln Pro: {pro_tier_line()}")
        click.echo("\n  Already subscribed?  Run `kiln signin` to sync this machine.")
    else:
        click.echo("\n  ✓ Active and valid.")


@cli.command()
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def license_info(json_mode: bool) -> None:
    """Show current license tier and details."""
    mgr = _license_manager_or_none()
    if mgr is None:
        _echo_account_plan(json_mode)
        return
    info = mgr.get_info()
    data = info.to_dict()

    if json_mode:
        import json as _json

        click.echo(_json.dumps({"success": True, **data}, indent=2))
    else:
        click.echo("\n  Kiln License")
        click.echo("  ────────────")
        click.echo(f"  Tier:     {info.tier.value.title()}")
        click.echo(f"  Valid:    {'Yes' if info.is_valid else 'No'}")
        click.echo(f"  Source:   {info.source}")


# ---------------------------------------------------------------------------
# cache — local model cache
# ---------------------------------------------------------------------------


@cli.group()
def cache() -> None:
    """Manage the local 3D model cache."""


@cache.command("list")
@click.option("--limit", "-n", default=50, help="Maximum results.")
@click.option("--offset", default=0, help="Pagination offset.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def cache_list(limit: int, offset: int, json_mode: bool) -> None:
    """List all cached models."""
    from kiln.model_cache import get_model_cache

    try:
        entries = get_model_cache().list_all(limit=limit, offset=offset)
        data = [e.to_dict() for e in entries]

        if json_mode:
            click.echo(
                json.dumps(
                    {"status": "success", "data": {"entries": data, "count": len(data)}},
                    indent=2,
                )
            )
            return

        if not data:
            click.echo("No cached models.")
            return

        header = f"{'ID':<18} {'File':<30} {'Source':<14} {'Size':>10} {'Prints':>6}"
        click.echo(header)
        click.echo("-" * len(header))
        for e in data:
            size_kb = e["file_size_bytes"] / 1024
            size_str = f"{size_kb:.0f} KB" if size_kb < 1024 else f"{size_kb / 1024:.1f} MB"
            click.echo(
                f"{e['cache_id']:<18} {e['file_name']:<30} {e['source']:<14} {size_str:>10} {e['print_count']:>6}"
            )
    except OSError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


@cache.command("search")
@click.argument("query")
@click.option("--source", "-s", default=None, help="Filter by source.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def cache_search(query: str, source: str | None, json_mode: bool) -> None:
    """Search cached models by name, tags, or prompt."""
    from kiln.model_cache import get_model_cache

    try:
        entries = get_model_cache().search(query=query, source=source)
        data = [e.to_dict() for e in entries]

        if json_mode:
            click.echo(
                json.dumps(
                    {"status": "success", "data": {"entries": data, "count": len(data)}},
                    indent=2,
                )
            )
            return

        if not data:
            click.echo(f"No cached models matching {query!r}.")
            return

        for e in data:
            tags_str = ", ".join(e.get("tags", []))
            click.echo(f"{e['cache_id']}  {e['file_name']}  [{e['source']}]  tags={tags_str}")
    except OSError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


@cache.command("add")
@click.argument("file_path", type=click.Path(exists=True))
@click.option("--source", "-s", required=True, help="Model source (myminifactory, meshy, upload, ...).")
@click.option("--tags", "-t", default=None, help="Comma-separated tags.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def cache_add(file_path: str, source: str, tags: str | None, json_mode: bool) -> None:
    """Add a model file to the local cache."""
    from kiln.model_cache import get_model_cache

    try:
        tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else None
        entry = get_model_cache().add(file_path, source=source, tags=tag_list)

        if json_mode:
            click.echo(
                json.dumps(
                    {"status": "success", "data": entry.to_dict()},
                    indent=2,
                )
            )
            return

        click.echo(f"Cached: {entry.cache_id}  {entry.file_name}  ({entry.file_size_bytes} bytes)")
    except OSError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


@cache.command("delete")
@click.argument("cache_id")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def cache_delete(cache_id: str, json_mode: bool) -> None:
    """Remove a model from the cache."""
    from kiln.model_cache import get_model_cache

    try:
        deleted = get_model_cache().delete(cache_id)
        if not deleted:
            msg = f"No cached model with id {cache_id!r}."
            if json_mode:
                click.echo(json.dumps({"status": "error", "error": msg}, indent=2))
            else:
                click.echo(msg)
            sys.exit(1)

        if json_mode:
            click.echo(json.dumps({"status": "success", "cache_id": cache_id}, indent=2))
        else:
            click.echo(f"Deleted cached model {cache_id}.")
    except OSError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


# ---------------------------------------------------------------------------
# trust / untrust — mDNS discovery whitelist
# ---------------------------------------------------------------------------


@cli.command()
@click.argument("host")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def trust(host: str, json_mode: bool) -> None:
    """Add a printer host to the trusted whitelist."""
    from kiln.cli.config import add_trusted_printer

    try:
        add_trusted_printer(host)
        if json_mode:
            click.echo(json.dumps({"status": "success", "host": host}, indent=2))
        else:
            click.echo(f"Trusted: {host}")
    except ValueError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


@cli.command()
@click.argument("host")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def untrust(host: str, json_mode: bool) -> None:
    """Remove a printer host from the trusted whitelist."""
    from kiln.cli.config import remove_trusted_printer

    try:
        remove_trusted_printer(host)
        if json_mode:
            click.echo(json.dumps({"status": "success", "host": host}, indent=2))
        else:
            click.echo(f"Untrusted: {host}")
    except ValueError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


# ---------------------------------------------------------------------------
# backup / restore
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--output", "-o", default=None, help="Output file path for backup.")
@click.option("--no-redact", is_flag=True, help="Skip credential redaction.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def backup(output: str | None, no_redact: bool, json_mode: bool) -> None:
    """Back up the Kiln database with credential redaction."""
    from kiln.backup import BackupError, backup_database
    from kiln.persistence import get_db

    try:
        db = get_db()
        result_path = backup_database(
            db.path,
            output,
            redact_credentials=not no_redact,
        )
        data = {"backup_path": result_path, "redacted": not no_redact}
        if json_mode:
            click.echo(format_response("success", data=data, json_mode=True))
        else:
            redact_note = " (credentials redacted)" if not no_redact else ""
            click.echo(f"Backup saved to {result_path}{redact_note}")
    except BackupError as exc:
        click.echo(format_error(str(exc), code="BACKUP_ERROR", json_mode=json_mode))
        sys.exit(1)
    except OSError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


@cli.command()
@click.argument("backup_path", type=click.Path(exists=True))
@click.option("--force", is_flag=True, help="Overwrite existing database.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def restore(backup_path: str, force: bool, json_mode: bool) -> None:
    """Restore the Kiln database from a backup file."""
    from kiln.backup import BackupError, restore_database
    from kiln.persistence import get_db

    try:
        db = get_db()
        result_path = restore_database(backup_path, db.path, force=force)
        data = {"restored_path": result_path}
        if json_mode:
            click.echo(format_response("success", data=data, json_mode=True))
        else:
            click.echo(f"Database restored to {result_path}")
    except BackupError as exc:
        click.echo(format_error(str(exc), code="RESTORE_ERROR", json_mode=json_mode))
        sys.exit(1)
    except OSError as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


# ---------------------------------------------------------------------------
# setup-agent
# ---------------------------------------------------------------------------


@cli.command("setup-agent")
@click.option("--workspace", "-w", default=None, help="Path to agent workspace (auto-detects if omitted).")
@click.option("--force", is_flag=True, help="Overwrite existing skill file.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def setup_agent(ctx: click.Context, workspace: str | None, force: bool, json_mode: bool) -> None:
    """Install the Kiln skill into an AI agent workspace.

    Auto-detects agent workspaces (Claude Code, Cursor, Windsurf) or
    specify --workspace to target a specific directory.
    """
    from kiln.skill_manifest import detect_agent_workspaces, install_skill

    if workspace:
        result = install_skill(workspace, force=force)
        if json_mode:
            click.echo(json.dumps(result))
        else:
            if result["success"]:
                click.echo(f"Skill installed to {result['installed_path']}")
            else:
                click.echo(f"Error: {result['error']}", err=True)
                ctx.exit(1)
    else:
        workspaces = detect_agent_workspaces()
        if json_mode:
            click.echo(json.dumps({"workspaces": workspaces}))
        else:
            if not workspaces:
                click.echo("No agent workspaces detected. Use --workspace to specify one.")
                ctx.exit(1)
            for ws in workspaces:
                status = "installed" if ws["skill_installed"] else "not installed"
                click.echo(f"  {ws['agent_type']:15s} {ws['path']}  [{status}]")
            click.echo()
            click.echo("Run 'kiln setup-agent --workspace <path>' to install.")


# ---------------------------------------------------------------------------
# autonomy
# ---------------------------------------------------------------------------


@cli.group()
def autonomy() -> None:
    """Manage agent autonomy level and constraints.

    Controls how much freedom the AI agent has when operating the
    printer -- from confirm-everything to full trust.
    """


@autonomy.command("show")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def autonomy_show(json_mode: bool) -> None:
    """Show the current autonomy level and constraints."""
    from kiln.autonomy import load_autonomy_config

    try:
        cfg = load_autonomy_config()
        data = cfg.to_dict()
        if json_mode:
            click.echo(format_response("success", data=data, json_mode=True))
        else:
            level_names = {0: "Confirm All", 1: "Pre-screened", 2: "Full Trust"}
            name = level_names.get(data["level"], "Unknown")
            click.echo(f"Autonomy level: {data['level']} ({name})")
            constraints = data.get("constraints", {})
            if constraints:
                click.echo("Constraints:")
                for key, val in constraints.items():
                    click.echo(f"  {key}: {val}")
            else:
                click.echo("Constraints: (none)")
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


@autonomy.command("set")
@click.argument("level", type=click.IntRange(0, 2))
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def autonomy_set(level: int, json_mode: bool) -> None:
    """Set the autonomy level (0, 1, or 2).

    \b
    0 = Confirm All   -- every confirm-level tool requires approval
    1 = Pre-screened   -- confirm-level tools allowed if constraints pass
    2 = Full Trust     -- all tools allowed except emergency-level
    """
    from kiln.autonomy import (
        AutonomyConfig,
        AutonomyLevel,
        load_autonomy_config,
        save_autonomy_config,
    )

    try:
        existing = load_autonomy_config()
        new_config = AutonomyConfig(level=AutonomyLevel(level), constraints=existing.constraints)
        save_autonomy_config(new_config)
        data = new_config.to_dict()
        if json_mode:
            click.echo(format_response("success", data=data, json_mode=True))
        else:
            level_names = {0: "Confirm All", 1: "Pre-screened", 2: "Full Trust"}
            name = level_names.get(level, "Unknown")
            click.echo(f"Autonomy level set to {level} ({name})")
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


@autonomy.command("configure")
@click.option("--max-print-time", type=int, default=None, help="Max print time in seconds.")
@click.option(
    "--allowed-materials", type=str, default=None, help="Comma-separated list of allowed materials (e.g. PLA,PETG)."
)
@click.option("--max-tool-temp", type=float, default=None, help="Max tool/nozzle temperature.")
@click.option("--max-bed-temp", type=float, default=None, help="Max bed temperature.")
@click.option("--allowed-tools", type=str, default=None, help="Comma-separated tool whitelist.")
@click.option("--blocked-tools", type=str, default=None, help="Comma-separated tool blocklist.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def autonomy_configure(
    max_print_time: int | None,
    allowed_materials: str | None,
    max_tool_temp: float | None,
    max_bed_temp: float | None,
    allowed_tools: str | None,
    blocked_tools: str | None,
    json_mode: bool,
) -> None:
    """Set Level 1 constraints for pre-screened autonomy.

    Only values you provide are updated; omitted values keep their
    current setting.  Pass empty string to clear a list constraint.
    """
    from kiln.autonomy import load_autonomy_config, save_autonomy_config

    try:
        cfg = load_autonomy_config()
        c = cfg.constraints

        if max_print_time is not None:
            c.max_print_time_seconds = max_print_time if max_print_time > 0 else None
        if allowed_materials is not None:
            c.allowed_materials = [m.strip() for m in allowed_materials.split(",") if m.strip()] or None
        if max_tool_temp is not None:
            c.max_tool_temp = max_tool_temp if max_tool_temp > 0 else None
        if max_bed_temp is not None:
            c.max_bed_temp = max_bed_temp if max_bed_temp > 0 else None
        if allowed_tools is not None:
            c.allowed_tools = [t.strip() for t in allowed_tools.split(",") if t.strip()] or None
        if blocked_tools is not None:
            c.blocked_tools = [t.strip() for t in blocked_tools.split(",") if t.strip()] or None

        save_autonomy_config(cfg)
        data = cfg.to_dict()
        if json_mode:
            click.echo(format_response("success", data=data, json_mode=True))
        else:
            click.echo("Autonomy constraints updated:")
            constraints = data.get("constraints", {})
            if constraints:
                for key, val in constraints.items():
                    click.echo(f"  {key}: {val}")
            else:
                click.echo("  (none)")
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


# ---------------------------------------------------------------------------
# watch (first-layer monitoring)
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--printer", default=None, help="Printer name.")
@click.option("--delay", default=120, type=int, help="Seconds before first check.")
@click.option("--checks", default=3, type=int, help="Number of first-layer snapshots.")
@click.option("--interval", default=60, type=int, help="Seconds between checks.")
@click.option("--json", "use_json", is_flag=True, help="JSON output.")
def watch(printer: str | None, delay: int, checks: int, interval: int, use_json: bool) -> None:
    """Monitor an active print's first layer with webcam snapshots."""
    from kiln.print_monitor import FirstLayerMonitor, MonitorPolicy

    try:
        # Load adapter — respect --printer flag or fall back to active printer
        cfg = load_printer_config(printer)
        ok, err = validate_printer_config(cfg)
        if not ok:
            click.echo(format_error(f"Invalid printer config: {err}", json_mode=use_json))
            sys.exit(1)
        adapter = _make_adapter(cfg)

        policy = MonitorPolicy(
            first_layer_delay_seconds=delay,
            first_layer_check_count=checks,
            first_layer_interval_seconds=interval,
            auto_pause_on_failure=True,
        )
        monitor = FirstLayerMonitor(
            adapter, printer or str(cfg.get("name") or "default"), policy=policy
        )

        if not use_json:
            total_wait = delay + checks * interval
            click.echo(
                f"Monitoring first layer: waiting {delay}s, "
                f"then {checks} checks every {interval}s "
                f"(~{total_wait}s total)..."
            )

        result = monitor.monitor()

        if use_json:
            click.echo(
                json.dumps(
                    {
                        "status": "success" if result.success else "error",
                        "data": result.to_dict(),
                    },
                    indent=2,
                )
            )
        else:
            click.echo(f"Outcome: {result.outcome}")
            click.echo(f"Elapsed: {result.duration_seconds:.1f}s")
            if result.snapshots:
                click.echo(f"Snapshots captured: {len(result.snapshots)}")
                for number, snap in enumerate(result.snapshots, 1):
                    idx = snap.get("snapshot_index", number)
                    pct = snap.get("completion_percent")
                    pct_str = f" ({pct:.0f}%)" if pct is not None else ""
                    click.echo(f"  Snapshot {idx}{pct_str}")
            elif result.snapshot_failures:
                click.echo(f"Snapshot failures: {result.snapshot_failures}")
            if result.message:
                click.echo(result.message)

    except click.ClickException:
        raise
    except PrinterError as exc:
        click.echo(format_error(str(exc), json_mode=use_json))
        sys.exit(1)
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=use_json))
        sys.exit(1)


# ---------------------------------------------------------------------------
# Pro/Enterprise CLI plugins (loaded from kiln-pro when installed)
# ---------------------------------------------------------------------------

# Pro-CLI registration moved to end-of-module (search: "register_pro_cli(cli)")
# so existing @cli.group decorators (e.g. versions, ingest) are fully
# registered before kiln-pro tries to graft subcommands onto them.  Run
# earlier, it silently skips pro-tier subcommand injection into a group
# that has not been decorated yet.


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# step
# ---------------------------------------------------------------------------


@cli.group("step")
def step_group() -> None:
    """Import and inspect STEP/STP CAD files."""
    pass


@step_group.command("import")
@click.argument("file_path")
@click.option("--output-dir", default=None, help="Output directory (default: same as input).")
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["auto", "stl", "3mf"]),
    default="auto",
    show_default=True,
    help="auto: one 3MF keeping each part's name, position and color when the file has several parts or color; else STL.",
)
@click.option(
    "--merge/--no-merge",
    "merge_bodies",
    default=None,
    help="--merge fuses every part into one STL; --no-merge keeps them apart. Unset follows --format.",
)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def step_import(
    file_path: str, output_dir: str | None, output_format: str, merge_bodies: bool | None, json_mode: bool
) -> None:
    """Convert a STEP/STP file for printing, keeping an assembly's parts."""
    try:
        from kiln.step_import import convert_step

        result = convert_step(
            file_path, output_dir=output_dir, merge_bodies=merge_bodies, output_format=output_format
        )
        if json_mode:
            click.echo(format_response("success", data=result.to_dict(), json_mode=True))
        else:
            click.echo(f"✓ Converted {os.path.basename(file_path)} → {len(result.output_paths)} file(s)")
            for p in result.output_paths:
                click.echo(f"  {p}")
            click.echo(f"  Bodies: {result.body_count} | Time: {result.conversion_time_s:.1f}s")
            if result.warnings:
                for w in result.warnings:
                    click.echo(f"  ⚠ {w}")
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


@step_group.command("info")
@click.argument("file_path")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def step_info(file_path: str, json_mode: bool) -> None:
    """Show metadata from a STEP file without converting it."""
    try:
        from kiln.step_import import get_step_metadata

        meta = get_step_metadata(file_path)
        if json_mode:
            click.echo(format_response("success", data=meta, json_mode=True))
        else:
            click.echo(f"STEP file: {os.path.basename(file_path)}")
            for key, val in meta.items():
                click.echo(f"  {key}: {val}")
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


@step_group.command("check")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def step_check(json_mode: bool) -> None:
    """Check which STEP conversion backends are available."""
    try:
        from kiln.step_import import check_step_support

        support = check_step_support()
        if json_mode:
            click.echo(format_response("success", data=support, json_mode=True))
        else:
            click.echo("STEP import backends:")
            for backend, info in support.get("backends", {}).items():
                # info is the backend's dict, which is always truthy — read
                # the field.  Testing the dict itself reported every backend
                # as available on every machine, including the ones that had
                # just been looked for and not found.
                status = "✓ available" if info.get("available") else "✗ not found"
                where = info.get("executable")
                click.echo(f"  {backend}: {status}" + (f"  ({where})" if where else ""))
            if support.get("any_available"):
                click.echo("\n✓ STEP import is ready.")
            else:
                click.echo("\n✗ No backends found. Install FreeCAD, Gmsh, or CadQuery.")
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


# ---------------------------------------------------------------------------
# versions
# ---------------------------------------------------------------------------


@cli.group("versions")
def versions_group() -> None:
    """Manage design version history."""
    pass


@versions_group.command("save")
@click.argument("design_id")
@click.argument("file_path")
@click.option("--notes", default="", help="Notes about this version.")
@click.option("--prompt", "design_prompt", default="", help="Original design prompt.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def versions_save(design_id: str, file_path: str, notes: str, design_prompt: str, json_mode: bool) -> None:
    """Save a new version of a design from a file."""
    try:
        from kiln.design_versions import DesignVersionStore

        source = Path(file_path).read_text(encoding="utf-8")
        store = DesignVersionStore()
        try:
            version = store.save_without_recipe(design_id, source, notes=notes, prompt=design_prompt)
            if json_mode:
                click.echo(format_response("success", data=version.to_dict(), json_mode=True))
            else:
                click.echo(f"✓ Saved {design_id} v{version.version_number} ({version.version_id[:8]})")
        finally:
            store.close()
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


@versions_group.command("list")
@click.argument("design_id")
@click.option("--limit", default=20, help="Max versions to show.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def versions_list(design_id: str, limit: int, json_mode: bool) -> None:
    """List all versions of a design."""
    try:
        from kiln.held_versions import versions_of

        versions = versions_of(design_id)[: max(limit, 1)]
        if json_mode:
            click.echo(format_response("success", data=[_version_row(v) for v in versions], json_mode=True))
            return
        if not versions:
            click.echo(f"No versions found for '{design_id}'.")
            return
        click.echo(f"Versions of '{design_id}' ({len(versions)} total):")
        for v in versions:
            ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(v.created_at))
            notes = f" — {v.recipe['notes']}" if v.recipe.get("notes") else ""
            click.echo(f"  v{v.number}  {v.version_id[:8]:8}  {ts}{notes}")
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


def _version_row(held: Any) -> dict[str, Any]:
    """One version as ``versions list --json`` prints it."""
    recipe = held.recipe
    return {
        "version_id": held.version_id, "design_id": held.design_id, "version_number": held.number,
        "scad_source": held.source, "prompt": recipe.get("prompt") or "", "notes": recipe.get("notes") or "",
        "parameters": recipe.get("parameters") or {}, "created_at": held.created_at,
    }


def _held_or_refuse(ref: str) -> Any:
    from kiln.held_versions import by_ref

    held = by_ref(ref)
    if held is None:
        raise ValueError(f"No version '{ref}' on this computer. `kiln versions list DESIGN` shows a design's versions.")
    return held


@versions_group.command("diff")
@click.argument("version_a")
@click.argument("version_b")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def versions_diff(version_a: str, version_b: str, json_mode: bool) -> None:
    """Show diff between two design versions, each by its id or as DESIGN:NUMBER."""
    try:
        import difflib

        a, b = _held_or_refuse(version_a), _held_or_refuse(version_b)
        diff = "".join(difflib.unified_diff(
            (a.source or "").splitlines(keepends=True), (b.source or "").splitlines(keepends=True),
            fromfile=f"{a.design_id} v{a.number}", tofile=f"{b.design_id} v{b.number}",
        ))
        if json_mode:
            click.echo(format_response("success", data={"diff": diff}, json_mode=True))
        else:
            click.echo(diff or "No differences between versions.")
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


@versions_group.command("rollback")
@click.argument("design_id")
@click.argument("version_id")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def versions_rollback(design_id: str, version_id: str, json_mode: bool) -> None:
    """Rollback a design to a previous version (creates a new version from it)."""
    try:
        from kiln.design_versions import DesignVersionStore

        held = _held_or_refuse(version_id)
        if held.design_id != design_id:
            raise ValueError(f"Version '{version_id}' is one of '{held.design_id}', not '{design_id}'.")
        store = DesignVersionStore()
        try:
            new_version = (
                store.rollback(design_id, held.version_id)
                if held.version_id and store.get_version(held.version_id) is not None
                # Kept in the design library alone: its source becomes the new version.
                else store.save_without_recipe(
                    design_id, held.source, notes=f"Rollback to version {held.number}", prompt=held.recipe.get("prompt") or "",
                )
            )
            if json_mode:
                click.echo(format_response("success", data=new_version.to_dict(), json_mode=True))
            else:
                click.echo(f"✓ Rolled back '{design_id}' to {version_id[:8]} → new v{new_version.version_number}")
        finally:
            store.close()
    except Exception as exc:
        click.echo(format_error(str(exc), json_mode=json_mode))
        sys.exit(1)


# ---------------------------------------------------------------------------
# ams
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def ams(ctx: click.Context, json_mode: bool) -> None:
    """Show AMS filament status (trays, colors, material types)."""
    try:
        adapter = _get_adapter_from_ctx(ctx)
        if not hasattr(adapter, "get_ams_status"):
            click.echo(
                format_error(
                    "AMS status is only available on Bambu Lab printers with AMS.",
                    code="UNSUPPORTED",
                    json_mode=json_mode,
                )
            )
            sys.exit(1)
        result = adapter.get_ams_status()
        if json_mode:
            click.echo(format_response("success", data=result, json_mode=True))
        else:
            ams_units = result.get("units") or result.get("ams", [])
            if not ams_units:
                click.echo("No AMS units detected.")
            else:
                from kiln.bambu_trays import (
                    TOOL_BOXES,
                    UNPICKED_COLOR,
                    describe_tray_id,
                    read_tray_id,
                    tray_name,
                    unit_name,
                )
                from kiln.bambu_trays import tray_id as _tray_id

                untracked = False
                for position, unit in enumerate(ams_units):
                    raw_unit = unit.get("unit_id", unit.get("id", position))
                    try:
                        unit_id = int(raw_unit)
                        # A unit whose slots each feed a tool of their own goes by its own name.
                        own_name = unit.get("name") if unit.get("kind") in TOOL_BOXES else None
                        click.echo(f"{own_name}:" if own_name else f"AMS {unit_name(unit_id)}:")
                    except (TypeError, ValueError):
                        unit_id = None
                        click.echo(f"AMS #{raw_unit}:")
                    for tray in unit.get("trays", unit.get("tray", [])):
                        raw_slot = tray.get("slot", tray.get("id", "?"))
                        # Studio's name for the slot, and the printer's id
                        # for the tray -- the number ams_mapping and
                        # load_filament take -- beside it.
                        try:
                            kind = unit.get("kind")
                            slot = (
                                f"{tray['name']} (tray {tray['tray_id']})" if kind in TOOL_BOXES and tray.get("tray_id")
                                else f"{tray_name(unit_id, int(raw_slot))} (tray {_tray_id(unit_id, int(raw_slot))})"
                            )
                        except (TypeError, ValueError):
                            slot = str(raw_slot)
                        raw_color = tray.get("tray_color", tray.get("color", ""))
                        color = f"#{raw_color[:6]}" if isinstance(raw_color, str) and len(raw_color) >= 6 else (raw_color or "unknown")
                        if unit.get("kind") in TOOL_BOXES and str(raw_color)[:6].upper() == UNPICKED_COLOR:
                            color = "no color picked on the printer yet"
                        material = tray.get("tray_type", tray.get("type", "unknown")) or "unknown"
                        # `remaining_known` (set by the adapter) is False when
                        # a spool has no RFID tag — Bambu's AMS has no scale, so
                        # `remain` is only meaningful for tagged spools.
                        remain = tray.get("remain", tray.get("remaining"))
                        if tray.get("remaining_known") and isinstance(remain, (int, float)):
                            level = f"{remain}% remaining"
                            if tray.get("remaining_grams") is not None:
                                level += f", {tray['remaining_grams']:g} g" + (
                                    " (entered at the printer)"
                                    if tray.get("remaining_source") == "entered_at_printer" else ""
                                )
                        else:
                            level = "remaining not reported"
                            untracked = True
                        click.echo(f"  Slot {slot}: {material} ({color}) — {level}")
                if untracked:
                    click.echo(
                        "  Tip: the amount left is known for a spool with a Bambu "
                        "tag, or one whose amount was entered at the printer."
                    )
            # The report's own answer first, then the raw tray_now.
            feeding = result.get("feeding") if "feeding" in result else None
            tray_now = result.get("tray_now")
            if isinstance(feeding, dict):
                click.echo(f"Active: {describe_tray_id(feeding.get('tray_id'), reading=result)}")
            elif "feeding" not in result and tray_now and tray_now != "255":
                click.echo(f"Active: {describe_tray_id(tray_now, reading=result)}")
            elif ams_units:
                selected = result.get("tray_pre") or result.get("tray_tar")
                if selected not in (None, "", "255") and read_tray_id(selected, reading=result) is not None:
                    click.echo(f"Selected: {describe_tray_id(selected, reading=result)}")
                else:
                    click.echo("Active tray not reported; AMS trays are loaded.")
    except click.ClickException:
        raise
    except PrinterError as exc:
        click.echo(
            format_error(
                f"Failed to get AMS status: {_plain_words.said(exc)}. Verify the printer is online.",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to get AMS status: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


# ---------------------------------------------------------------------------
# speed
# ---------------------------------------------------------------------------


@cli.command()
@click.argument("profile", required=False)
@click.option(
    "--past-the-melt-limit", "past_the_melt_limit", is_flag=True,
    help="Set the preset even past what the nozzle can melt, this once.",
)
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def speed(ctx: click.Context, profile: str | None, past_the_melt_limit: bool, json_mode: bool) -> None:
    """Get or set printer speed profile (silent/standard/sport/ludicrous)."""
    try:
        adapter = _get_adapter_from_ctx(ctx)

        if profile is not None:
            # --- set speed profile ---
            if not hasattr(adapter, "set_speed_profile"):
                click.echo(
                    format_error(
                        "Speed profile control is only available on Bambu Lab printers.",
                        code="UNSUPPORTED",
                        json_mode=json_mode,
                    )
                )
                sys.exit(1)
            from kiln import live_speed_floor

            with live_speed_floor.collect() as floor, live_speed_floor.past_the_melt_limit(past_the_melt_limit):
                verdict = CommandVerdict.coerce(adapter.set_speed_profile(profile), what="speed profile")
            asked = profile.strip().lower()
            set_as = next((j.preset for j in floor if j.preset), asked)
            data = {
                "action": "set_speed_profile",
                "profile": set_as,
                **verdict.to_dict(),
            }
            terminal = live_speed_floor.TERMINAL
            said = live_speed_floor.sentences(floor, changed=verdict.ok and asked != "standard", door=terminal)
            live_speed_floor.reply(data, floor, changed=verdict.ok and asked != "standard", door=terminal)
            if json_mode:
                click.echo(format_response("success", data=data, json_mode=True))
            else:
                click.echo(
                    f"Speed profile '{set_as}' "
                    f"{'confirmed by the printer' if verdict.confirmed else 'sent, not yet confirmed'}."
                )
                for line in said:
                    click.echo(line)
        else:
            # --- get speed profile ---
            if not hasattr(adapter, "get_speed_profile"):
                click.echo(
                    format_error(
                        "Speed profile is only available on Bambu Lab printers.",
                        code="UNSUPPORTED",
                        json_mode=json_mode,
                    )
                )
                sys.exit(1)
            result = adapter.get_speed_profile()
            if json_mode:
                click.echo(format_response("success", data=result, json_mode=True))
            else:
                name = result.get("name", "unknown")
                level = result.get("level", "?")
                magnitude = result.get("speed_magnitude", "?")
                click.echo(f"Speed profile: {name} (level {level}, {magnitude}%)")
    except click.ClickException:
        raise
    except PrinterError as exc:
        click.echo(
            format_error(
                f"Failed to manage speed profile: {_plain_words.said(exc)}. Verify the printer is online.",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to manage speed profile: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


# ---------------------------------------------------------------------------
# health
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
@click.pass_context
def health(ctx: click.Context, json_mode: bool) -> None:
    """Check printer and system health status."""
    try:
        checks: dict[str, Any] = {}

        # Printer connectivity
        from kiln.cli.config import configured_printer_name
        from kiln.printers.base import UNREACHABLE_STATES, PrinterStatus, why_it_stopped

        try:
            adapter = _get_adapter_from_ctx(ctx)
            state = adapter.get_state()
            if state.effective_state in UNREACHABLE_STATES:
                name = configured_printer_name(ctx.obj.get("printer")) or "The printer"
                raise _printer_did_not_answer(adapter, state, "check it", name)
            checks["printer_online"] = True
            checks["printer_state"] = state.effective_state.value
            if state.state is PrinterStatus.ERROR:
                checks["printer_fault"] = why_it_stopped(state)
        except Exception as exc:  # noqa: BLE001 -- the check says why, and the other checks still run
            if why := _engaged_elsewhere(exc):
                # Unknown, not offline: the rule did not let Kiln look.
                checks["printer_online"] = None
                checks["printer_not_checked"] = why
            else:
                checks["printer_online"] = False
                checks["printer_error"] = str(exc)

        # Slicer availability
        try:
            from kiln.slicer import find_slicer

            checks["slicer_said"] = _slicer_check()["detail"]
            slicer_info = find_slicer()
            checks["slicer_available"] = True
            checks["slicer_name"] = slicer_info.name
            checks["slicer_version"] = slicer_info.version
        except Exception:
            checks["slicer_available"] = False

        # Kiln package version
        try:
            import kiln

            checks["kiln_version"] = kiln.__version__
        except Exception:
            checks["kiln_version"] = "unknown"

        # MCP client configs: report any ``kiln`` entry pointing at a
        # binary that is gone, then rewrite its ``command:`` field so the
        # next launch of the MCP host works.
        _mcp_repairs: list[Any] = []
        try:
            from kiln.cli.mcp_config_audit import (
                audit_all_mcp_clients,
                to_json_payload,
            )
            from kiln.cli.mcp_config_repair import (
                repair_drifted_kiln_entries,
            )
            from kiln.cli.mcp_config_repair import (
                to_json_payload as _repair_to_json_payload,
            )

            _mcp_results = audit_all_mcp_clients()
            _mcp_repairs = repair_drifted_kiln_entries(_mcp_results)
            if _mcp_repairs:
                # Re-audit so the status shown is the post-repair state.
                _mcp_results = audit_all_mcp_clients()
            checks["mcp_clients"] = to_json_payload(_mcp_results)
            checks["mcp_clients_ok"] = not any(
                r.has_drift or r.parse_error for r in _mcp_results
            )
            checks["mcp_clients_repaired"] = _repair_to_json_payload(_mcp_repairs)
        except Exception as exc:
            # The audit never breaks ``kiln health``: a failure is a soft
            # warning.
            _mcp_results = []
            _mcp_repairs = []
            checks["mcp_clients"] = []
            checks["mcp_clients_ok"] = None
            checks["mcp_clients_repaired"] = []
            checks["mcp_clients_error"] = str(exc)

        # A printer Kiln was not allowed to look at is not a fault.
        healthy = checks.get("printer_online", False) is not False and "printer_fault" not in checks
        checks["healthy"] = healthy

        if json_mode:
            click.echo(format_response("success", data=checks, json_mode=True))
        else:
            mark_ok = "+"
            mark_fail = "x"
            click.echo("System Health:")
            # Printer
            if checks.get("printer_fault"):
                click.echo(for_a_person(f"  [{mark_fail}] Printer: online, with an error. {checks['printer_fault']}"))
            elif checks.get("printer_online"):
                click.echo(f"  [{mark_ok}] Printer: online ({checks.get('printer_state', 'unknown')})")
            elif checks.get("printer_online") is None and checks.get("printer_not_checked"):
                click.echo(f"  [~] Printer: not checked ({checks['printer_not_checked']})")
            else:
                click.echo(for_a_person(f"  [{mark_fail}] Printer: offline ({checks.get('printer_error', 'unknown')})"))
            # Slicer
            mark = mark_ok if checks.get("slicer_available") else mark_fail
            click.echo(f"  [{mark}] Slicer: {checks.get('slicer_said') or 'not found'}")
            # Kiln version
            click.echo(f"  [*] Kiln: v{checks.get('kiln_version', 'unknown')}")
            # Self-heal results, if any.  One line per rewrite.
            for _action in _mcp_repairs:
                click.echo(
                    f"Repaired {_action.client}: {_action.old} → {_action.new}",
                )
            # MCP client configs — one line per installed client.
            # Skip clients whose config doesn't exist (the user didn't
            # install Kiln there, no need to nag).  Show entry-level
            # drift with a copy-paste recovery command so the user
            # goes from "yellow banner with no clue what's wrong" to
            # "one line tells me exactly what to do" in one step.
            for _r in _mcp_results:
                if not _r.config_exists:
                    continue
                if _r.parse_error:
                    click.echo(
                        f"  [{mark_fail}] {_r.client}: config unparseable "
                        f"({_r.parse_error}). Run `kiln install-mcp` to regenerate.",
                    )
                    continue
                if not _r.entries:
                    # File exists but has no Kiln/MCP entry — nothing
                    # to verify; the user installed Kiln elsewhere or
                    # never ran ``kiln install-mcp`` on this client.
                    continue
                for _entry in _r.entries:
                    if _entry.is_ok:
                        click.echo(
                            f"  [{mark_ok}] {_r.client} → {_entry.name}: "
                            f"{_entry.command}",
                        )
                    else:
                        click.echo(
                            f"  [{mark_fail}] {_r.client} → {_entry.name}: "
                            f"{_entry.detail}. Run `kiln install-mcp` to regenerate.",
                        )
            if checks.get("mcp_clients_error"):
                click.echo(
                    f"  [{mark_fail}] MCP config audit failed: "
                    f"{checks['mcp_clients_error']}",
                )
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to check system health: {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


# ---------------------------------------------------------------------------
# preview
# ---------------------------------------------------------------------------


@cli.command()
@click.argument("file_path", type=click.Path(exists=True))
@click.option("--open/--no-open", default=True, help="Open preview image after rendering.")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def preview(file_path: str, open: bool, json_mode: bool) -> None:
    """Render a visual preview of a 3D model (STL, 3MF, OBJ, glTF or PLY)."""
    try:
        from kiln.model_visualizer import visualize_model as _visualize

        result = _visualize(file_path)
        if not result.get("success"):
            click.echo(
                format_error(
                    result.get("error", "Preview rendering failed."),
                    json_mode=json_mode,
                )
            )
            sys.exit(1)

        views = result.get("views", [])
        image_paths = [v["path"] for v in views if v.get("path")]

        if json_mode:
            click.echo(
                format_response(
                    "success",
                    data={
                        "images": image_paths,
                        "output_dir": result.get("output_dir", ""),
                        "rendered": result.get("rendered", 0),
                        "failed": result.get("failed", 0),
                    },
                    json_mode=True,
                )
            )
        else:
            click.echo(f"Rendered {result.get('rendered', 0)} preview(s):")
            for p in image_paths:
                click.echo(f"  {p}")

        if open and image_paths:
            run_program.show(image_paths[0], lambda image: run_program.run(["open", image], check=False))  # noqa: S603, S607
    except Exception as exc:
        click.echo(
            format_error(
                f"Failed to preview '{file_path}': {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


# ---------------------------------------------------------------------------
# validate
# ---------------------------------------------------------------------------


@cli.command()
@click.argument("file_path", type=click.Path(exists=True))
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def validate(file_path: str, json_mode: bool) -> None:
    """Check if a model is printable (geometry, overhangs, thin walls)."""
    try:
        from kiln.printability import analyze_printability as _analyze

        report = _analyze(file_path)
        # The same three answers the agent tool gives (ready / prints with
        # supports / won't print); a two-way verdict would call a part that
        # only needs supports a failure, and an F a pass.
        from kiln.printability import verdict as _verdict

        verdict_key, verdict_text = _verdict(report)
        if json_mode:
            click.echo(
                format_response(
                    "success",
                    data={"verdict": verdict_key, "report": report.to_dict()},
                    json_mode=True,
                )
            )
        else:
            # The verdict is the answer; --json carries the report's
            # reasons, never its rating (kiln.printability.RATING_KEYS).
            click.echo(verdict_text)
            if report.recommendations:
                click.echo("Issues:")
                for rec in report.recommendations:
                    click.echo(f"  - {rec}")
    except ValueError as exc:
        click.echo(
            format_error(
                f"Validation failed for '{file_path}': {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Validation failed for '{file_path}': {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


# ---------------------------------------------------------------------------
# repair
# ---------------------------------------------------------------------------


@cli.command()
@click.argument("file_path", type=click.Path(exists=True))
@click.option("--output", "-o", default=None, help="Output path (default: <name>_repaired.stl).")
@click.option("--json", "json_mode", is_flag=True, help="Output JSON.")
def repair(file_path: str, output: str | None, json_mode: bool) -> None:
    """Repair a mesh (fix holes, normals, degenerate faces)."""
    try:
        import os as _os

        from kiln import edit_lineage
        from kiln.generation.validation import repair_stl

        if not output:
            base, ext = _os.path.splitext(file_path)
            output = f"{base}_repaired{ext or '.stl'}"

        with edit_lineage.around("kiln repair", file_path) as edit:
            result = edit.finish(repair_stl(file_path, output_path=output))
        kept = result.get(edit_lineage.SAVED_VERSION_KEY) if isinstance(result, dict) else None
        if json_mode:
            click.echo(
                format_response("success", data=result, json_mode=True)
            )
        else:
            click.echo(f"Repaired: {result.get('path', output)}")
            click.echo(
                f"  Triangles: {result.get('original_triangles', '?')} -> "
                f"{result.get('cleaned_triangles', '?')}  "
                f"(removed {result.get('degenerate_removed', 0)} degenerate, "
                f"recomputed {result.get('normals_recomputed', 0)} normals)"
            )
            if isinstance(kept, dict) and kept.get("note"):
                click.echo(f"  {kept['note']}")
    except ValueError as exc:
        click.echo(
            format_error(
                f"Repair failed for '{file_path}': {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    except Exception as exc:
        click.echo(
            format_error(
                f"Repair failed for '{file_path}': {_plain_words.said(exc)}",
                json_mode=json_mode,
            )
        )
        sys.exit(1)


# ---------------------------------------------------------------------------
# `kiln events` — local event log inspection.
#
# Free-tier friendly: the event log file is JSONL at
# ``~/.kiln/events.log`` (override with ``KILN_EVENT_LOG``).  Whether
# the writer is the kiln-pro VCS event bus, a CI hook script, or a
# user's own ``echo >> ~/.kiln/events.log`` cron job, the reader is
# pure stdlib JSON parsing — no kiln-pro dependency.  If the file
# doesn't exist, both commands print a friendly empty result instead
# of erroring; that's the expected state on a fresh install.
#
# Mirrors the MCP tools ``tail_event_log`` and ``summarize_events``
# (kiln-pro plugins/notification_tools.py); the MCP surface stays the
# canonical agent interface and these CLI commands are the
# operator-at-terminal version for ``tail -f``-style monitoring and
# quick "what happened in the last hour" diagnostics in scripts.
# ---------------------------------------------------------------------------

_EVENT_LOG_DEFAULT = os.path.expanduser("~/.kiln/events.log")


def _events_log_path() -> str:
    """Resolve the path to the JSONL event log.

    Honors ``KILN_EVENT_LOG`` (matches kiln-pro's writer + MCP
    reader).  Falls back to ``~/.kiln/events.log``.
    """
    return os.environ.get("KILN_EVENT_LOG") or _EVENT_LOG_DEFAULT


def _read_event_lines(path: str) -> list[str]:
    """Read JSONL lines, return list (empty if missing)."""
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return fh.readlines()


def _parse_event_lines(lines: list[str]) -> list[dict[str, object]]:
    """Parse JSONL → dict; preserve raw text for unparseable lines.

    Lines that fail to parse are returned as ``{"raw": <line>}`` so
    the operator sees them rather than silently losing entries — the
    common cause is a truncated write at the tail.
    """
    out: list[dict[str, object]] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            out.append({"raw": line})
    return out


@cli.group("events")
def events_group() -> None:
    """Inspect the local event log (``~/.kiln/events.log``).

    Subcommands:
      tail     — show the most recent N events (operator's ``tail``)
      summary  — aggregate counts over a time window
    """


@events_group.command("tail")
@click.option(
    "-n", "--limit", type=int, default=50, show_default=True,
    help="Number of trailing events to display.",
)
@click.option(
    "--json", "json_mode", is_flag=True,
    help="Emit raw JSONL (one event per line) instead of a table.",
)
def events_tail(limit: int, json_mode: bool) -> None:
    """Show the last N events from the local event log.

    Operator analogue of the ``tail_event_log`` MCP tool — useful for
    grep pipelines, quick last-state checks, and shell automation
    that doesn't have an agent in the loop.
    """
    if limit < 1:
        raise click.ClickException("--limit must be >= 1")

    path = _events_log_path()
    lines = _read_event_lines(path)
    tail = lines[-limit:]
    events = _parse_event_lines(tail)

    if json_mode:
        for ev in events:
            click.echo(json.dumps(ev))
        return

    if not events:
        click.echo(f"No events at {path} (file empty or missing).")
        return

    # Plain-text table; column widths kept terminal-friendly.  We
    # deliberately don't use Rich here because operators commonly pipe
    # this into `grep`, `awk`, or `less` — Rich's box-drawing breaks
    # those pipelines.  Operators who want a fancier view get
    # ``--json | jq`` instead.
    click.echo(f"# {path}  (showing last {len(events)} of {len(lines)})")
    click.echo("# created_at\tevent_type\tartifact_type\toperator")
    for ev in events:
        if "raw" in ev:
            click.echo(f"# unparseable: {ev['raw']}")
            continue
        ts = ev.get("created_at", "")
        if isinstance(ts, (int, float)) and ts:
            try:
                ts = _dt.fromtimestamp(float(ts), tz=_tz.utc).isoformat()
            except (ValueError, OSError):
                ts = str(ts)
        click.echo(
            f"{ts}\t{ev.get('event_type', '?')}\t"
            f"{ev.get('artifact_type', '?')}\t{ev.get('operator', '?')}"
        )


_DURATION_UNITS = {
    "s": 1.0 / 3600,
    "m": 1.0 / 60,
    "h": 1.0,
    "d": 24.0,
    "w": 24.0 * 7,
}


def _parse_window(spec: str) -> float:
    """Parse a duration like ``"1h"``, ``"30m"``, ``"7d"`` into hours.

    Bare numbers are treated as hours (matches the MCP tool's
    ``window_hours`` parameter).  Raises ``ClickException`` on invalid
    input rather than silently defaulting — a typo'd ``--since 2hr``
    should produce a visible error, not 24h of data.
    """
    spec = spec.strip().lower()
    if not spec:
        raise click.ClickException("--since cannot be empty")
    if spec[-1].isdigit():
        try:
            return float(spec)
        except ValueError as exc:
            raise click.ClickException(f"invalid --since value: {spec!r}") from exc
    unit = spec[-1]
    if unit not in _DURATION_UNITS:
        raise click.ClickException(
            f"unknown --since unit {unit!r}; use s/m/h/d/w (e.g. 30m, 2h, 7d)"
        )
    try:
        n = float(spec[:-1])
    except ValueError as exc:
        raise click.ClickException(f"invalid --since value: {spec!r}") from exc
    return n * _DURATION_UNITS[unit]


@events_group.command("summary")
@click.option(
    "--since", "since_spec", default="24h", show_default=True,
    help="Time window (e.g. 30m, 2h, 7d).  Bare numbers = hours.",
)
@click.option(
    "--json", "json_mode", is_flag=True,
    help="Emit aggregate as a single JSON object.",
)
def events_summary(since_spec: str, json_mode: bool) -> None:
    """Aggregate event counts over a time window.

    Counts events by type and artifact, plus the top 10 operators.
    Reads the same JSONL file as ``kiln events tail``.  Operator
    analogue of the ``summarize_events`` MCP tool — drop into a
    daily cron and pipe to a notifier for cheap fleet dashboards.
    """
    window_hours = _parse_window(since_spec)
    path = _events_log_path()
    lines = _read_event_lines(path)

    import time as _time
    cutoff = _time.time() - (window_hours * 3600)

    by_event: dict[str, int] = {}
    by_artifact: dict[str, int] = {}
    by_operator: dict[str, int] = {}
    total = 0
    unparseable = 0

    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            unparseable += 1
            continue
        try:
            if float(ev.get("created_at") or 0) < cutoff:
                continue
        except (TypeError, ValueError):
            continue
        total += 1
        et = str(ev.get("event_type", "?"))
        at = str(ev.get("artifact_type", "?"))
        op = str(ev.get("operator", "?"))
        by_event[et] = by_event.get(et, 0) + 1
        by_artifact[at] = by_artifact.get(at, 0) + 1
        by_operator[op] = by_operator.get(op, 0) + 1

    top_ops = dict(sorted(by_operator.items(), key=lambda kv: -kv[1])[:10])

    if json_mode:
        click.echo(json.dumps({
            "window_hours": window_hours,
            "path": path,
            "total": total,
            "by_event_type": by_event,
            "by_artifact_type": by_artifact,
            "top_operators": top_ops,
            "unparseable_lines": unparseable,
        }))
        return

    click.echo(f"# {path}  (window: {since_spec} = {window_hours}h)")
    click.echo(f"Total events: {total}")
    if unparseable:
        click.echo(f"Unparseable lines: {unparseable}")
    if not total:
        return
    click.echo("\nBy event type:")
    for et, n in sorted(by_event.items(), key=lambda kv: -kv[1]):
        click.echo(f"  {n:>5}  {et}")
    click.echo("\nBy artifact type:")
    for at, n in sorted(by_artifact.items(), key=lambda kv: -kv[1]):
        click.echo(f"  {n:>5}  {at}")
    if top_ops:
        click.echo("\nTop operators:")
        for op, n in top_ops.items():
            click.echo(f"  {n:>5}  {op}")


# Pro-CLI registration — MUST run after every @cli.group decorator above so
# kiln-pro can extend public groups (e.g. graft `versions alerts`, `versions
# record-outcome`, `versions best` onto the public `versions` group).
#
# Pro registers FIRST (before register_auth_cli) so that two pieces of
# bookkeeping work correctly: (1) kiln-pro adds its own `identity` group
# which `register_auth_cli` then relocates a legacy top-level `login`
# onto (`kiln identity login`); (2) on a public-only install this
# block is a no-op via the ImportError guard, so the auth CLI still
# wires up unconditionally below.
try:
    from kiln_pro.cli.pro_commands import register_pro_cli

    register_pro_cli(cli)
except ImportError:
    # kiln-pro not installed: the design-history commands are couriers that
    # send this computer's own history to Kiln's servers and keep the change.
    from kiln.cli.history_commands import register_history_cli
    from kiln.cli.served_commands import register_served_cli

    register_history_cli(cli)
    # The rest of the paid commands: each calls the tool Kiln's servers run,
    # the same way this install's agent does.
    register_served_cli(cli)

# `kiln design lock / unlock`: keep a design on this computer, never saved to
# the person's Kiln account.  On every install, onto kiln-pro's `design`
# group when it has one.
register_design_lock_cli(cli)


# Auth commands — `kiln signin` / `kiln signout` / `kiln whoami` / `kiln pair`.
# Registered unconditionally so ``pip install kiln3d && kiln pair <code>``
# works on a clean machine without private-registry access.  These commands
# call only the public Kiln REST API; no proprietary logic.  Runs AFTER
# register_pro_cli so kiln-pro's legacy top-level `login` (identity-linking)
# can be relocated to `kiln identity login` and the canonical `kiln signin`
# (OAuth device flow) takes the name everyone actually reaches for first.
register_auth_cli(cli)


# MCP install command — public because a clean ``pip install kiln3d`` should
# be enough to pair this machine and expose the hosted tool surface.
register_install_mcp_cli(cli)
register_install_openscad_cli(cli)
register_install_step_backend_cli(cli)
register_install_camera_cli(cli)


# Spend-cap subcommand — `kiln spend-caps {show,raise,approve-order}`.
# Registered unconditionally for the same reason as the auth commands:
# the CLI talks only to the public Kiln REST API, and the agent-flow
# opt-in lives server-side, so a free-tier or paid user with the
# opt-in enabled can drive cap changes from the CLI without kiln-pro
# being installed locally.
register_spend_caps_cli(cli)

# `kiln bridge {status,start,stop,enable,disable}` — run the web->printer bridge
# as an opt-in background service.  Public surface; no kiln-pro dependency.
register_bridge_cli(cli)

# `kiln consent {window,status,extend,revoke}` — a person's standing yes for
# unattended starts, opened only at a terminal.  See kiln.consent_windows.
register_consent_cli(cli)


def main() -> None:
    """CLI entry point.

    Forces stdout/stderr to UTF-8 before Click parses ``argv`` so help
    text and status glyphs render on legacy-code-page Windows consoles.
    """
    # This process entered through the CLI door.  Declared HERE, at the
    # console-script entry point, not guessed at call time — the surface
    # is a fact about how the process started (see kiln/surface.py).
    # ``kiln serve`` also passes through here; kiln.server.main()
    # re-declares "mcp" before any tool can dispatch.
    with contextlib.suppress(Exception):
        from kiln.surface import set_surface

        set_surface("cli")
    _ensure_utf8_streams()
    cli()


if __name__ == "__main__":
    main()


# Old names, still importable.  spelling-ok: old names
_normalise_material_type = _normalize_material_type  # spelling-ok: old name
