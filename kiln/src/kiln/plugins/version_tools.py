"""Design version control tools plugin.

Provides MCP tools for tracking version history of parametric designs —
save revisions, view diffs, rollback to earlier versions, and search
through design history.

Versions are stored as JSON sidecar files (`.kiln_recipe.vN.json`) under
``~/.kiln/designs/<design_id>/``.  The :mod:`kiln.design_recipe` module
is the single source of truth; the legacy SQLite store
(:mod:`kiln.design_versions`) is no longer used here.

Auto-discovered by :func:`~kiln.plugin_loader.register_all_plugins` —
no manual imports needed.
"""

from __future__ import annotations

import logging
from contextlib import ExitStack
from typing import Any

from kiln import plain_words as _plain_words
from kiln.errors import HostedUnavailableError
from kiln.tool_annotations import creates, destructive, read_only
from kiln.version_numbers import numbers_lock

_logger = logging.getLogger(__name__)

_DESIGNS_ROOT = "~/.kiln/designs"

#: Said when the library cannot be answered for from here.  A refusal that
#: does not name where the thing DOES work reads as Kiln being broken.
_HOSTED_REFUSAL = (
    "Your design library is not available on the hosted Kiln API: it lives "
    "on the machine that made the designs, and this server keeps no "
    "per-account copy of it. Run this from your local Kiln install or the "
    "CLI, where your files are."
)


def library_root() -> str:
    """Where this computer's design library is: ``KILN_DESIGNS_DIR`` when it
    is set, as kiln-pro reads it too, else ``~/.kiln/designs``.  Two answers
    to this would hide every design from whichever half reads the other's."""
    import os

    return os.path.expanduser(os.environ.get("KILN_DESIGNS_DIR") or _DESIGNS_ROOT)


def _designs_root() -> str:
    """The design-library root — the one place this module resolves it.

    Refuses on the hosted multi-tenant deploy.  ``~/.kiln/designs`` is keyed
    by names the CALLER picks, and the hosted server runs ONE ``~/.kiln`` for
    every customer: two people who both have a "mug" share a directory, and
    the box has no persistent volume, so whichever write won is discarded on
    the next deploy.  A save that reports success there is wrong twice over.

    The read side is worse than the write side and is why this sits at the
    root rather than only on the per-design path: ``search_design_versions``
    walks every directory under here and returns the recipe text it matches,
    so on a shared box it answers one customer with another's design names,
    prompts and notes.

    Raises ``HostedUnavailableError`` — a ``ValueError`` subclass, so every
    tool's existing envelope handling still shapes it into ``{"ok": False,
    "error": ...}``, and a TYPE, so each tool catches it explicitly before
    its generic handler.  A bare ``ValueError`` reached the caller too, but
    only because every broad handler happened to return ``str(exc)``
    verbatim; nothing enforced that, and a refusal downgraded to an
    ordinary failure is the silence this resolver exists to remove.
    """
    from kiln.runtime_env import is_hosted_multitenant

    if is_hosted_multitenant():
        raise HostedUnavailableError(_HOSTED_REFUSAL)
    return library_root()


def _design_dir(design_id: str) -> str:
    """Return the absolute path to the directory for *design_id*.

    ``design_id`` is caller-supplied at every door in this module, and two
    of those doors do not take it directly — ``compare_design_versions`` and
    ``get_design_version`` pull it out of a ``design_id:N`` reference — so
    the check belongs here, at the one path both routes pass through, and
    not on the arguments of whichever tool someone remembers.  A name that
    would resolve outside the library (``"../../pwned"``) is refused before
    any directory is created.
    """
    import os

    root = _designs_root()
    if not isinstance(design_id, str) or not design_id.strip():
        raise ValueError("design_id must be a non-empty name")

    # Compare RESOLVED paths rather than screening the string for "/" and
    # "..": the resolved parent is the property actually wanted, and it
    # holds for spellings a blocklist misses, for symlinks, and for macOS's
    # /var -> /private/var aliasing.  A design that does not exist yet still
    # resolves — this decides where a write MAY land, so it must not depend
    # on whether it has landed before.
    real_root = os.path.realpath(root)
    target = os.path.realpath(os.path.join(real_root, design_id))
    if os.path.dirname(target) != real_root or target == real_root:
        raise ValueError(
            f"design_id must be a simple name, not a path: {design_id!r}"
        )
    return target


def _ensure_design_dir(design_id: str) -> str:
    """Create and return the design directory, creating it if needed."""
    import os

    path = _design_dir(design_id)
    os.makedirs(path, exist_ok=True)
    return path


def _versioned_recipe_path(design_dir: str, version: int) -> str:
    """Return the path of a versioned recipe snapshot file."""
    import os

    return os.path.join(design_dir, f".kiln_recipe.v{version}.json")


def _after_save_here(result: dict, design_id: str, read: Any, missing: ImportError) -> None:
    """What a version saved on an install without kiln-pro adds to *result*.

    A version saved from its model file (*read*: its recipe, when the door
    reads the file it was handed) first joins its goal in the person's Kiln
    account (:func:`kiln._pro_goal_bridge.join_saved`), so what comes back
    beside the kept copy is there before anything is pushed.  Then this
    computer's history records the version and, when the person turned
    automatic saving on in their Kiln account, saves it there too
    (:func:`kiln.history_courier.after_local_save`).  *missing* is the
    ImportError the save's kiln-pro step raised: only one saying kiln-pro
    itself is not installed counts.  kiln-pro records and saves its own
    versions and reads their files itself, so an ImportError from inside its
    step adds nothing here and nothing is sent.
    """
    import sys

    if (missing.name or "").split(".")[0] != "kiln_pro" or sys.modules.get("kiln_pro") is not None:
        return
    if read is not None:
        from kiln._pro_goal_bridge import join_saved

        join_saved(result, read.brief_id or "", read.stl_path or "")
    from kiln.history_courier import after_local_save

    result.update(after_local_save(design_id))


#: Said when a version was kept on this computer but its history record did
#: not take it, so nothing would ever push it.
NOT_IN_HISTORY = (
    "This version is kept on this computer, but it could not be added to the "
    "design's history, so a push will not carry it. Save it again to try once more."
)


def _note_not_in_history(result: dict, registration: dict | None) -> None:
    """Say so in *result* when a version did not reach its history record."""
    if registration is None:
        result["warnings"] = [*(result.get("warnings") or []), NOT_IN_HISTORY]


def _file_version_here(
    result: dict,
    design_id: str,
    recipe: Any,
    scad_source: str | None,
    saving: ExitStack,
    *,
    enrich: dict[str, Any] | None = None,
) -> None:
    """File a version a door just saved, into *result*.

    With kiln-pro on this computer: its provenance when *enrich* is given,
    then the design's branch record (:func:`_register_on_branch`).  Without
    it: the version's goal in the person's Kiln account when *enrich* is
    given, then this computer's history, and the person's account when they
    turned automatic saving on (:func:`_after_save_here`).  Every door in
    this module that saves a version files it here.
    """
    try:
        from kiln_pro.bridge import pro_features

        if enrich is not None:
            enriched = pro_features.enrich_version(result["version"], **enrich)
            result["version"] = enriched
            mesh_diff = enriched.get("mesh_diff")
            if mesh_diff and mesh_diff.get("warnings"):
                result["warnings"] = mesh_diff["warnings"]
        registration = _register_on_branch(pro_features, design_id, recipe, scad_source, saving)
        _note_not_in_history(result, registration)
        if registration:
            result["version"]["branch"] = registration
            if registration.get("warnings"):
                result["warnings"] = [*(result.get("warnings") or []), *registration["warnings"]]
    except ImportError as missing:
        saving.close()
        _after_save_here(result, design_id, recipe if enrich is not None else None, missing)
    # A part printed before it was saved: its print is one of this design's.
    from kiln.print_links import link_soon

    link_soon()


def _register_on_branch(
    pro_features: Any, design_id: str, recipe: Any, scad_source: str | None, saving: ExitStack | None = None,
) -> dict | None:
    """Hand a version just saved here to the branch record, with its number.

    One call for every door in this module that saves a version, so each
    lands on the design's branch (and can be pushed) under the number its
    recipe already carries: the branch record never counts its own.
    Returns the registration, or ``None`` when this install keeps no branch
    record.  (A kiln-pro whose registration takes no number is called
    without it.)

    *saving* is the door's hold of the design's numbers lock.  It is let go
    once the version is filed, and only then does the branch record do what
    it left for afterwards (``after_filed``: sending the version to the
    person's account, when they turned that on), so nothing slow or over a
    network runs while another save of the design waits.
    """
    import inspect

    register = getattr(pro_features, "register_saved_version", None)
    if register is None:
        if saving is not None:
            saving.close()
        return None
    accepts = inspect.signature(register).parameters
    extra: dict[str, Any] = {}
    if "version_number" in accepts:
        extra["version_number"] = recipe.version
    if "after_filed" in accepts:
        extra["after_filed"] = True
    try:
        registration = register(
            design_id=design_id,
            scad_source=scad_source,
            stl_path=recipe.stl_path or None,
            prompt=recipe.prompt or "",
            parameters=recipe.parameters,
            notes=recipe.notes or "",
            **extra,
        )
    finally:
        if saving is not None:
            saving.close()
    afterwards = registration.pop("after_filed", None) if isinstance(registration, dict) else None
    if callable(afterwards):
        afterwards()
    return registration


def _shown(entry: dict[str, Any], design_id: str, kept: str | None = None) -> dict[str, Any]:
    """*entry* under the name its design is shown by (*kept*, when it has one
    and this version was kept without).  ``name_chosen`` is false for a name
    no person gave."""
    from kiln.design_names import own_name, shown_as

    if "name" not in entry:
        return entry
    name = own_name(entry["name"], design_id) or kept
    return {**entry, "name": name or shown_as(entry["name"], design_id), "name_chosen": name is not None}


def _version_entry(held: Any) -> dict[str, Any]:
    """A version as the version list and the version search show one."""
    from datetime import datetime, timezone

    return {
        "version": held.number,
        "version_id": held.version_id,
        "created": held.recipe.get("created") or datetime.fromtimestamp(held.created_at, tz=timezone.utc).isoformat(),
        "name": held.name,
        "notes": held.recipe.get("notes") or "",
    }


def _load_versioned_recipe(design_dir: str, version: int) -> Any:
    """Load a specific versioned recipe or raise ValueError if not found.

    A version its design keeps under another file name, or only in its
    history, is loaded from there; its path is then that file's, or empty."""
    import os

    from kiln.design_recipe import DesignRecipe, load_recipe
    from kiln.held_versions import versions_of

    path = _versioned_recipe_path(design_dir, version)
    if os.path.isfile(path):
        return load_recipe(path), path
    held = next((v for v in versions_of(os.path.basename(design_dir)) if v.number == version), None)
    if held is None:
        raise ValueError(f"Version {version} not found in {design_dir}")
    if held.recipe_path is not None:
        return load_recipe(str(held.recipe_path)), str(held.recipe_path)
    return DesignRecipe.from_dict({**held.recipe, "name": held.name}), ""


class _VersionToolsPlugin:
    """Design version control tools.

    Tools:
        - save_design_version
        - list_design_versions
        - diff_design_versions
        - rollback_design_version
        - get_design_version
        - search_design_versions
        - lock_design
    """

    @property
    def name(self) -> str:
        return "version_tools"

    @property
    def description(self) -> str:
        return "Design version control — track, diff, and rollback parametric design revisions"

    def register(self, mcp: Any) -> None:
        """Register design version control tools with the MCP server."""

        @mcp.tool(annotations=creates("Save a design version"))
        def save_design_version(
            design_id: str,
            scad_source: str,
            prompt: str = "",
            parameters: dict | None = None,
            notes: str = "",
            provenance: dict | None = None,
            stl_path: str = "",
            parent_version_id: str = "",
            goal_id: str = "",
            intent_hash: str = "",
            gcode_path: str = "",
        ) -> dict:
            """Save a new version of a parametric design.

            Automatically computes a unified diff from the previous version,
            increments the version number, and persists a versioned recipe
            sidecar (``~/.kiln/designs/<design_id>/.kiln_recipe.vN.json``).

            On Kiln Pro a save also fingerprints the mesh, warns when features
            are lost between versions, and writes a ``.kiln.json`` provenance
            sidecar that travels with the STL.

            Args:
                design_id: Identifier grouping versions of the same design.
                scad_source: Full OpenSCAD source code for this version.
                prompt: The natural-language prompt that produced this version.
                parameters: Parametric values used for generation.
                notes: Free-text notes for this version.
                provenance: Context on how this version was created.
                    Recommended keys: ``tools_used``, ``change_summary``,
                    ``source_files``.
                stl_path: Path to the output STL file.  When given, the
                    version's mesh is fingerprinted and the reply warns if
                    features were lost since the parent version.
                parent_version_id: Which earlier version the mesh
                    fingerprint is compared against.  Omitted, the most
                    recent existing version is the parent (and the source
                    diff always uses that one).
                goal_id: Optional saved-goal id from ``design_session``.
                    When supplied, the new version's recipe records the
                    link so the audit's "matches what you asked for" gate,
                    the brief failure_history wiring, and the
                    ``compare_design_versions`` intent diff all join back
                    to the goal.  When omitted, an earlier version's
                    ``goal_id`` (read from the parent recipe) is
                    inherited automatically.
                intent_hash: Optional content hash of the brief's derived
                    intent payload, paired with ``goal_id``.  Same
                    inheritance fall-back as ``goal_id``.
                gcode_path: Optional sliced file of this version (G-code, or
                    a 3MF carrying a sliced plate).  The slicer's own time
                    estimate in it is kept on the version, and the reply's
                    ``print_time`` says it ("About 3h 1m, the slicer's
                    estimate.").  A file stating no time keeps nothing.  A
                    ``slicer_estimate`` in ``provenance`` is never kept: the
                    estimate is read from the file.  The person's own speed
                    ranges the file was sliced with (``speed_by_height``) are
                    kept the same way, from Kiln's record of that slice on
                    this computer, and the reply's ``sliced_speeds`` says
                    them; a ``speed_by_height`` in ``provenance`` is never
                    kept.

            Returns:
                The saved version record including version number, diff, and
                parent information.  Pro users also get provenance,
                mesh_fingerprint, and mesh_diff with regression warnings.
                A version saved with ``stl_path`` and a goal (named here or
                inherited) joins that goal in the person's Kiln account:
                ``saved_goal`` says whether it did, with the goal's
                ``safety_notes`` when it holds any, and for a model with
                separate parts ``motion`` says whether a stage plays it.  A
                version that could not join says why in ``saved_goal``; it
                is saved here either way.
            """
            import kiln.server as _srv
            if err := _srv._check_auth("cache"):
                return err

            import difflib

            from kiln.curve_resolution import apply_rule
            from kiln.slicer_estimate import RECORD_KEY, estimate_sentence, keep_estimate
            from kiln.speed_by_height import RECORD_KEY as SPEED_BY_HEIGHT_KEY
            from kiln.speed_by_height import keep_wish, wish_sentence

            # The slicer's estimate is read from the version's own sliced
            # file, and the speed ranges that file was sliced with from
            # Kiln's record of the slice: neither is taken from a caller's
            # provenance.
            if isinstance(provenance, dict):
                provenance = {
                    k: v for k, v in provenance.items() if k not in (RECORD_KEY, SPEED_BY_HEIGHT_KEY)
                } or None

            # Keep the source the part was compiled from: Kiln's engine
            # wrote its curve rule into it, so the kept copy carries it too
            # and rebuild_design makes the same part.
            if scad_source:
                scad_source = apply_rule(scad_source)

            from kiln import part_notes
            from kiln.design_recipe import (
                create_new_version,
                create_recipe,
                find_recipe,
                load_recipe,
                parameters_for_version,
                save_recipe,
            )

            # The design's numbers lock, held from taking this version's
            # number until its file is written and its history record
            # made: a pull never lands between those steps.
            saving = ExitStack()
            try:
                design_directory = _ensure_design_dir(design_id)
                saving.enter_context(numbers_lock(design_directory))
                existing_path = find_recipe(design_directory)

                if existing_path is None:
                    # First version — create a fresh recipe
                    first_parameters, left_out = parameters_for_version(None, scad_source, parameters)
                    recipe = create_recipe(
                        name=design_id,
                        parts=[],
                        source_scad=scad_source,
                        parameters=first_parameters,
                        notes=notes,
                    )
                    recipe.design_id = design_id
                    # No current recipe is not the same as no versions: a
                    # pulled design, or one whose record outlived its
                    # folder, already holds numbers.  This version takes
                    # the next one, never 1 over a kept file.
                    from kiln.version_numbers import numbers_on_record, reserve_version_number

                    recipe.version = reserve_version_number(
                        design_directory, also=lambda: numbers_on_record(design_id)
                    )
                    # save_recipe gives it the name the design already has.
                    recipe.prompt = prompt or None
                    recipe.provenance = provenance or None
                    recipe.stl_path = stl_path or None
                    # Saved-goal provenance (A4): caller-supplied wins.
                    recipe.brief_id = goal_id or None
                    recipe.intent_hash = intent_hash or None
                    diff_text: str | None = None
                else:
                    from kiln.version_numbers import holds_a_version

                    parent = load_recipe(existing_path)
                    # A slot made before anything was saved is not a
                    # version: the save into it is the design's first.
                    first = not holds_a_version(existing_path)
                    recipe = create_new_version(parent, existing_path, notes=notes)
                    if first:
                        diff_text = None
                        recipe.parent_version = None
                    else:
                        prev_scad = parent.source_scad or ""
                        diff_lines = list(
                            difflib.unified_diff(
                                prev_scad.splitlines(keepends=True),
                                scad_source.splitlines(keepends=True),
                                fromfile=f"v{parent.version}",
                                tofile=f"v{recipe.version}",
                            )
                        )
                        diff_text = "".join(diff_lines) if diff_lines else ""
                        recipe.changes = {"scad_source": "updated"} if diff_text else None
                    recipe.source_scad = scad_source
                    # A version records the parameters of its own source,
                    # never the ones another source was made with.
                    # A slot that holds no version yet has no parameters to
                    # keep, whatever it was made with.
                    recipe.parameters, left_out = parameters_for_version(
                        None if first else parent, scad_source, parameters
                    )
                    recipe.design_id = design_id
                    recipe.prompt = prompt or parent.prompt
                    recipe.provenance = provenance or None
                    if not first:
                        recipe.provenance = part_notes.from_before(recipe.provenance, parent.provenance)
                    recipe.stl_path = stl_path or None
                    # Saved-goal provenance (A4): caller-supplied wins;
                    # otherwise inherit from the parent recipe so an
                    # iteration of a brief-attached design doesn't
                    # silently lose the goal link.
                    recipe.brief_id = goal_id or parent.brief_id
                    recipe.intent_hash = intent_hash or parent.intent_hash

                recipe.provenance = keep_wish(
                    keep_estimate(recipe.provenance, gcode_path or None), gcode_path or None,
                )
                taken = recipe.version
                saved_path = save_recipe(recipe, design_directory)
                if diff_text and recipe.version != taken:
                    diff_text = diff_text.replace(f"+++ v{taken}\n", f"+++ v{recipe.version}\n", 1)
                result: dict = {
                    "ok": True,
                    "version": {
                        "design_id": design_id,
                        "version": recipe.version,
                        "path": saved_path,
                        "versioned_path": _versioned_recipe_path(
                            design_directory, recipe.version
                        ),
                        "created": recipe.created,
                        "prompt": recipe.prompt,
                        "notes": recipe.notes,
                        "parameters": recipe.parameters,
                        "diff_from_prev": diff_text,
                        "parent_version": recipe.parent_version,
                        "changes": recipe.changes,
                        "stl_path": recipe.stl_path,
                        "provenance": recipe.provenance,
                        "brief_id": recipe.brief_id,
                        "intent_hash": recipe.intent_hash,
                    },
                }
                if (print_time := estimate_sentence(recipe.provenance)) is not None:
                    result["version"]["print_time"] = print_time
                if (sliced_speeds := wish_sentence(recipe.provenance)) is not None:
                    result["version"]["sliced_speeds"] = sliced_speeds
                if left_out:
                    # Stated names this version's source does not set: they
                    # describe another source, so they are not recorded.
                    result["version"]["parameters_not_in_source"] = left_out

                _file_version_here(
                    result,
                    design_id,
                    recipe,
                    scad_source,
                    saving,
                    enrich={
                        "stl_path": stl_path or None,
                        "provenance": provenance,
                        "parent_version_id": parent_version_id or None,
                    },
                )
                saving.close()

                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(
                        result,
                        level="full",
                        source_path=recipe.stl_path or stl_path or None,
                    )
                except ImportError:
                    return result
            except HostedUnavailableError as exc:
                return {"ok": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
            except Exception as exc:
                _logger.exception("save_design_version failed")
                return {"ok": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
            finally:
                saving.close()

        @mcp.tool(annotations=read_only("List design versions"))
        def list_design_versions(design_id: str, limit: int = 20) -> dict:
            """List version history for a design, newest first.

            Args:
                design_id: The design whose versions to list.
                limit: Maximum number of versions to return (default 20).

            Returns:
                A list of version records ordered by version number
                descending, plus a ``scope`` block saying which store
                was read and whether the user's cloud-side versions are
                included.  Read ``scope`` before treating ``count`` as
                the design's whole history.
            """
            from kiln.design_names import kept_name
            from kiln.design_recipe import list_recipe_versions
            from kiln.held_versions import versions_of
            from kiln.store_scope import DESIGN_VERSIONS, scoped_store_response

            try:
                design_directory = _design_dir(design_id)
                versions = list_recipe_versions(design_directory)
                # And the ones no numbered recipe file here holds: saved with
                # `kiln versions save`, or kept only in the design's history.
                numbered = {v.get("version") for v in versions}
                versions.extend(_version_entry(v) for v in versions_of(design_id) if v.number not in numbered)
                versions.sort(key=lambda v: v["version"] if isinstance(v.get("version"), int) else 0)
                # newest first, then apply limit
                kept = kept_name(design_id)
                versions = [_shown(v, design_id, kept) for v in list(reversed(versions))[:limit]]
                return scoped_store_response(
                    {
                        "ok": True,
                        "design_id": design_id,
                        "count": len(versions),
                        "versions": versions,
                    },
                    store=DESIGN_VERSIONS,
                    items_key="versions",
                    filters={"design_id": design_id, "limit": limit},
                )
            except HostedUnavailableError as exc:
                return {"ok": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
            except Exception as exc:
                _logger.exception("list_design_versions failed")
                return {"ok": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Diff design versions"))
        def diff_design_versions(version_id_a: str, version_id_b: str) -> dict:
            """Compute a unified diff between two design versions.

            Version IDs are interpreted as ``<design_id>:<version_number>``
            (e.g. ``my-coaster:2``).  If no colon is present the string is
            treated as a plain version number and the tool will attempt to
            locate a design that contains that version.

            Args:
                version_id_a: The "from" version in ``design_id:N`` format.
                version_id_b: The "to" version in ``design_id:N`` format.

            Returns:
                A unified diff string showing changes from version A to B,
                and ``print_time_change`` when both versions keep the
                slicer's estimate ("At the sliced speed, the slicer's estimate
                went from about 2h 50m to about 3h 1m, 11m longer.").
            """
            import difflib

            from kiln.slicer_estimate import estimate_change

            try:
                design_id_a, ver_a = _parse_version_ref(version_id_a)
                design_id_b, ver_b = _parse_version_ref(version_id_b)

                dir_a = _design_dir(design_id_a)
                dir_b = _design_dir(design_id_b)

                recipe_a, _ = _load_versioned_recipe(dir_a, ver_a)
                recipe_b, _ = _load_versioned_recipe(dir_b, ver_b)

                source_a = recipe_a.source_scad or ""
                source_b = recipe_b.source_scad or ""

                diff_lines = list(
                    difflib.unified_diff(
                        source_a.splitlines(keepends=True),
                        source_b.splitlines(keepends=True),
                        fromfile=version_id_a,
                        tofile=version_id_b,
                    )
                )
                result = {"ok": True, "diff": "".join(diff_lines)}
                if (change := estimate_change(recipe_a.provenance, recipe_b.provenance)) is not None:
                    result["print_time_change"] = change
                return result
            except HostedUnavailableError as exc:
                return {"ok": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
            except ValueError as exc:
                return {"ok": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
            except Exception as exc:
                _logger.exception("diff_design_versions failed")
                return {"ok": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=destructive("Roll back a design"))
        def rollback_design_version(design_id: str, to_version_id: str) -> dict:
            """Rollback a design to a previous version.

            Creates a *new* version whose source matches the target version,
            preserving full history.  The new version's notes record the
            rollback origin.

            Args:
                design_id: The design to rollback.
                to_version_id: The version number (integer) or
                    ``design_id:N`` ref to restore.

            Returns:
                The newly created rollback version record.  A target version
                whose model is kept on the computer it was made on (it came
                from the person's Kiln account without it), with no source
                here to make it from, is refused with
                ``MODEL_KEPT_ELSEWHERE`` and nothing changes; one with its
                source is restored, and ``model_kept_elsewhere`` says where
                its model is.
            """
            import kiln.server as _srv
            if err := _srv._check_auth("cache"):
                return err

            import copy

            from kiln.design_recipe import (
                create_new_version,
                find_recipe,
                is_a_piece,
                load_recipe,
                part_facts,
                save_recipe,
            )
            from kiln.history_vault import model_kept_elsewhere

            saving = ExitStack()
            try:
                design_directory = _ensure_design_dir(design_id)
                # Held from taking the new version's number until its file
                # is written and its history record made, as a save holds it.
                saving.enter_context(numbers_lock(design_directory))

                # Parse the target version number
                _, target_ver = _parse_version_ref(to_version_id, default_design_id=design_id)
                target_recipe, target_path = _load_versioned_recipe(
                    design_directory, target_ver
                )

                if is_a_piece(target_recipe):
                    # A piece of a split is a part of the design, kept on a
                    # line of its own.  The design is always the whole part.
                    return {
                        "ok": False,
                        "code": "VERSION_IS_A_PIECE",
                        "error": (
                            f"Version {target_ver} of {design_id} is one piece of a split of it, "
                            f"not a version of the whole part, so {design_id} was not rolled back "
                            "to it and nothing changed. Roll back to a version of the whole part."
                        ),
                        "design_id": design_id,
                        "changed": False,
                    }

                # A version whose model stayed on the computer that made it
                # has nothing here to restore unless its source makes it.
                elsewhere = model_kept_elsewhere(target_path)
                if elsewhere is not None and not target_recipe.source_scad and not target_recipe.parts:
                    return {
                        "ok": False,
                        "code": "MODEL_KEPT_ELSEWHERE",
                        "error": (
                            f"{elsewhere} There is nothing on this computer to roll back to, "
                            f"so {design_id} was not rolled back and nothing changed."
                        ),
                        "design_id": design_id,
                        "changed": False,
                    }

                # Load current recipe as parent for the new rollback version
                existing_path = find_recipe(design_directory)
                if existing_path is None:
                    return {
                        "ok": False,
                        "error": f"No recipe found for design '{design_id}'",
                    }
                current = load_recipe(existing_path)

                rollback_notes = f"Rollback to v{target_ver}"
                new_recipe = create_new_version(
                    current,
                    existing_path,
                    changes={"rollback": f"restored from v{target_ver}"},
                    notes=rollback_notes,
                )
                # Copy source, parameters and mesh from the target version:
                # a part kept as a mesh is that mesh, and it was designed in
                # the layers the target version records.
                new_recipe.source_scad = target_recipe.source_scad
                new_recipe.parameters = dict(target_recipe.parameters)
                new_recipe.stl_path = target_recipe.stl_path
                # The restored part's own parts list and the facts that follow
                # it come from the target too, never from the version it
                # replaces.
                new_recipe.parts = copy.deepcopy(target_recipe.parts)
                new_recipe.merge_order = list(target_recipe.merge_order)
                new_recipe.provenance = part_facts(target_recipe.provenance)

                saved_path = save_recipe(new_recipe, design_directory)
                result = {
                    "ok": True,
                    "version": {
                        "design_id": design_id,
                        "version": new_recipe.version,
                        "path": saved_path,
                        "versioned_path": _versioned_recipe_path(
                            design_directory, new_recipe.version
                        ),
                        "created": new_recipe.created,
                        "notes": new_recipe.notes,
                        "restored_from_version": target_ver,
                        "parent_version": new_recipe.parent_version,
                        "changes": new_recipe.changes,
                        "stl_path": new_recipe.stl_path,
                    },
                }
                if elsewhere is not None:
                    result["version"]["model_kept_elsewhere"] = elsewhere
                # A rollback is a new version: it is filed the way a save
                # is, under the number on its recipe.
                _file_version_here(result, design_id, new_recipe, new_recipe.source_scad, saving)
                saving.close()
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(
                        result,
                        level="full",
                        source_path=target_recipe.stl_path or None,
                    )
                except ImportError:
                    return result
            except HostedUnavailableError as exc:
                return {"ok": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
            except ValueError as exc:
                return {"ok": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
            except Exception as exc:
                _logger.exception("rollback_design_version failed")
                return {"ok": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
            finally:
                saving.close()

        @mcp.tool(annotations=read_only("Get a design version"))
        def get_design_version(version_id: str) -> dict:
            """Retrieve a single design version by its ID.

            Use this to inspect the full source code, parameters, and notes
            for a specific version when you already know the version reference.

            Args:
                version_id: ``design_id:N`` reference (e.g. ``my-coaster:3``)
                    or a plain integer version number if the design_id is
                    unambiguous.

            Returns:
                The version record including source_scad, prompt,
                parameters, notes, and parent_version, and ``print_time``
                when the version keeps the slicer's estimate ("About 3h 1m
                at the sliced speed, the slicer's estimate.").  ``sliced_speeds``
                when it keeps the person's own speed ranges its file was
                sliced with.  ``model_kept_elsewhere`` when the version
                came from the person's Kiln account without its model (too
                large for the account): its model is kept on the computer it
                was made on, and the sentence says so, to tell as written.
                Returns an error if the version does not exist.
            """
            from kiln.history_vault import model_kept_elsewhere
            from kiln.slicer_estimate import estimate_sentence
            from kiln.speed_by_height import wish_sentence

            try:
                design_id, ver = _parse_version_ref(version_id)
                design_directory = _design_dir(design_id)
                recipe, path = _load_versioned_recipe(design_directory, ver)
                result = {
                    "ok": True,
                    "version": {
                        "design_id": design_id,
                        "version": recipe.version,
                        "path": path,
                        "created": recipe.created,
                        "prompt": recipe.prompt,
                        "notes": recipe.notes,
                        "source_scad": recipe.source_scad,
                        "parameters": recipe.parameters,
                        "parent_version": recipe.parent_version,
                        "changes": recipe.changes,
                        "stl_path": recipe.stl_path,
                        "provenance": recipe.provenance,
                    },
                }
                if (print_time := estimate_sentence(recipe.provenance)) is not None:
                    result["version"]["print_time"] = print_time
                if (sliced_speeds := wish_sentence(recipe.provenance)) is not None:
                    result["version"]["sliced_speeds"] = sliced_speeds
                if (elsewhere := model_kept_elsewhere(path)) is not None:
                    result["version"]["model_kept_elsewhere"] = elsewhere
                return result
            except HostedUnavailableError as exc:
                return {"ok": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
            except ValueError as exc:
                return {"ok": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
            except Exception as exc:
                _logger.exception("get_design_version failed")
                return {"ok": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Search design versions"))
        def search_design_versions(query: str, limit: int = 10) -> dict:
            """Search design versions by prompt, notes, or design name.

            Reads every version kept on this computer, wherever it is kept,
            and returns the ones whose prompt, notes, or name fields contain
            the query string (case-insensitive).

            Args:
                query: The search term (literal substring, not regex).
                limit: Maximum number of results to return (default 10).

            Returns:
                A list of matching version records, newest first, plus a
                ``scope`` block saying which store was searched and
                whether the user's cloud-side versions were included.  A
                miss here is only a miss in the stores ``scope`` names.
            """
            import os

            from kiln.held_versions import search
            from kiln.store_scope import DESIGN_VERSIONS, scoped_store_response

            try:
                # Through the shared resolver first: this tool reads EVERY
                # design, so on the shared hosted box it is the one door that
                # hands a caller other customers' design names, prompts and
                # notes, and the resolver refuses there.  A search that finds
                # nothing goes through the same disclosure as a hit, so
                # "nothing here" can never be read as "nothing anywhere".
                _designs_root()
                matches: list[dict[str, Any]] = [
                    {
                        **_shown(_version_entry(held), held.design_id),
                        "design_id": held.design_id,
                        "prompt": held.recipe.get("prompt") or "",
                        "parameters": held.recipe.get("parameters") or {},
                        **({"path": os.path.abspath(held.recipe_path)} if held.recipe_path is not None else {}),
                    }
                    for held in search(query)[: max(limit, 0)]
                ]

                return scoped_store_response(
                    {
                        "ok": True,
                        "query": query,
                        "count": len(matches),
                        "versions": matches,
                    },
                    store=DESIGN_VERSIONS,
                    items_key="versions",
                    filters={"query": query, "limit": limit},
                )
            except HostedUnavailableError as exc:
                return {"ok": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
            except Exception as exc:
                _logger.exception("search_design_versions failed")
                return {"ok": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=destructive("Keep a design on this computer"))
        def lock_design(design_id: str, locked: bool = True) -> dict:
            """Keep a design on this computer only: never saved to the person's Kiln account.

            A locked design is never saved to the Kiln account, by any door:
            a cloud push, an automatic save after each version, a push of one
            of its signed releases, or a pull request.  Each is refused and
            says the design is locked.  Branching, merging and the history
            views keep working; when Kiln's servers run one of those, the
            design passes through them for that call only and is not kept
            there.  Locking removes nothing already in the account.  Free on
            every plan.

            Args:
                design_id: The design to lock or unlock.
                locked: ``True`` (the default) to lock it, ``False`` to unlock it.

            Returns:
                ``locked`` (the state it is now in) and ``said``: a sentence
                to show the person, saying what the lock does and does not do.
            """
            import kiln.server as _srv
            if err := _srv._check_auth("cache"):
                return err

            try:
                _design_dir(design_id)
                from kiln.history_courier import set_lock

                answer = set_lock(design_id, locked)
                if answer.get("status") == "error":
                    return {"ok": False, **answer}
                return answer
            except HostedUnavailableError as exc:
                return {"ok": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
            except ValueError as exc:
                return {"ok": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
            except Exception as exc:
                _logger.exception("lock_design failed")
                return {"ok": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}


def _version_number(text: str) -> int:
    """The version number in ``"3"`` or ``"v3"``.

    :raises ValueError: If *text* is neither.
    """
    cleaned = text.strip()
    if cleaned[:1] in ("v", "V"):
        cleaned = cleaned[1:]
    return int(cleaned)


def _parse_version_ref(
    ref: str, *, default_design_id: str | None = None
) -> tuple[str, int]:
    """Parse a version reference into ``(design_id, version_number)``.

    Accepts ``"design_id:N"`` or a plain integer string when
    *default_design_id* is provided.  ``N`` may be written ``vN``, the
    way replies label a version.

    :raises ValueError: If the reference cannot be parsed.
    """
    if ":" in ref:
        parts = ref.split(":", 1)
        design_id = parts[0].strip()
        try:
            version = _version_number(parts[1])
        except ValueError as exc:
            raise ValueError(f"Invalid version number in ref '{ref}'") from exc
        return design_id, version
    if default_design_id is not None:
        try:
            return default_design_id, _version_number(ref)
        except ValueError as exc:
            raise ValueError(
                f"Cannot parse version number from '{ref}'. "
                "Use 'design_id:N' format."
            ) from exc
    raise ValueError(
        f"Version ref '{ref}' must be in 'design_id:N' format "
        "(e.g. 'my-coaster:3')."
    )


def register_plugin(mcp: Any) -> None:
    """Entry point for plugin auto-discovery."""
    _VersionToolsPlugin().register(mcp)


plugin = _VersionToolsPlugin()
