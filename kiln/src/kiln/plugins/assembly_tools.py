"""Multi-part assembly tools plugin.

Provides MCP tools for creating assemblies, adding parts and mating
interfaces, validating clearances, and composing multi-part models
into a single output.

Auto-discovered by :func:`~kiln.plugin_loader.register_all_plugins` --
no manual imports needed.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from kiln import plain_words as _plain_words
from kiln.named_plastic import ASSUMED, named, say_when_assumed
from kiln.tool_annotations import creates, read_only
from kiln.tool_args import parse_json_object

_logger = logging.getLogger(__name__)


def _assembly_state(assembly_json: Any) -> dict[str, Any]:
    """The assembly state a tool was handed, whatever shape it arrived in.

    Five doors take the state ``create_assembly`` returned, as the object or
    as its JSON string.  Raises ``ValueError`` with the parse error's own
    message so each door's existing ``except`` reports it.
    """
    state, err = parse_json_object(assembly_json, "assembly_json")
    if err is not None:
        # The doors' own ``except json.JSONDecodeError`` branch reports this,
        # for a bad string or a bad object alike.
        raise json.JSONDecodeError(err["error"]["message"], "", 0)
    if not state:
        raise json.JSONDecodeError(
            "`assembly_json` is required: pass the state `create_assembly` returned.", "", 0
        )
    return state


class _AssemblyToolsPlugin:
    """Multi-part assembly tools (clearance checking, joint validation, composition).

    Tools:
        - create_assembly
        - add_assembly_part
        - add_assembly_interface
        - validate_assembly
        - check_assembly_clearances
        - compose_assembly_parts
        - get_joint_recommendation
    """

    @property
    def name(self) -> str:
        return "assembly_tools"

    @property
    def description(self) -> str:
        return "Multi-part assembly tools (clearance checking, joint validation, composition)"

    def register(self, mcp: Any) -> None:
        """Register assembly tools with the MCP server."""

        @mcp.tool(annotations=read_only("Start an assembly description"))
        def create_assembly(name: str) -> dict:
            """Create a new empty assembly.

            Returns the assembly state as a JSON-serialisable dict that
            must be passed back to subsequent assembly tools.

            Args:
                name: Human-readable name for the assembly.
            """
            try:
                from kiln.assembly import create_assembly as _create

                assembly = _create(name)
                return {"success": True, "data": assembly.to_dict()}
            except Exception as exc:
                _logger.exception("Unexpected error in create_assembly")
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Add a part to an assembly"))
        def add_assembly_part(
            assembly_json: str | dict[str, Any],
            part_id: str,
            file_path: str,
            position_x: float = 0.0,
            position_y: float = 0.0,
            position_z: float = 0.0,
            material: str | None = None,
            role: str = "structural",
            color: str | None = None,
            install_after: list[str] | None = None,
            insertion_axis: list[float] | None = None,
            name: str | None = None,
        ) -> dict:
            """Add a part to an existing assembly.

            Parses the assembly from its JSON representation, appends
            the new part, and returns the updated assembly state.

            Args:
                assembly_json: JSON string of the current assembly state
                    (as returned by create_assembly or a previous tool call).
                part_id: Unique identifier for this part within the assembly.
                file_path: Path to the STL/OBJ mesh file for the part.
                position_x: X position offset in mm (default 0.0).
                position_y: Y position offset in mm (default 0.0).
                position_z: Z position offset in mm (default 0.0).
                material: The plastic the part prints in.  Left out, Kiln
                    assumes PLA and says so (``plastic``).
                role: Structural role of the part (default ``"structural"``).
                    ``"base"`` marks the part the build starts from.
                color: Optional color the part is shown in on Kiln's 3D
                    stage, written ``#rrggbb`` (for example ``"#f26b21"``).
                    Omit it to leave the choice to the stage.
                install_after: Build order, when it matters: the ids of the
                    parts that have to be in place before this one goes on
                    (a lid after what it covers, a frame after the shafts
                    it traps).  They may be added later.  Every assembly
                    tool keeps it and an assembly guide follows it;
                    ``validate_assembly`` says when it names a part that
                    does not exist or goes in a ring.
                insertion_axis: The direction this part travels to its seat,
                    as ``[x, y, z]`` in the assembly's frame (a pin pushed
                    in along +Y is ``[0, 1, 0]``).  Give it for a part that
                    sits inside another (a rod in a bore, a part on a
                    shaft), where its position alone cannot say which way
                    it went in.
                name: What a person calls the part, in your own words
                    (``"hare lever"``, ``"back camshaft spacer"``).  An
                    assembly guide prints it as written; omitted, the part
                    is worded from its id.
            """
            try:
                from kiln.assembly import Assembly, AssemblyPart

                assembly = Assembly.from_dict(_assembly_state(assembly_json))
                part = AssemblyPart(
                    part_id=part_id,
                    file_path=file_path,
                    position_mm=(position_x, position_y, position_z),
                    material=material,
                    role=role,
                    color=color,
                    install_after=list(install_after or []),
                    insertion_axis=tuple(insertion_axis) if insertion_axis else None,
                    name=name,
                )
                # Route through add_part so the duplicate-ID check and the
                # free-tier part limit apply here too — appending to the
                # list directly would bypass both.
                assembly.add_part(part)
                return say_when_assumed(material, {"success": True, "data": assembly.to_dict()})
            except json.JSONDecodeError as exc:
                return {"success": False, "error": "Kiln couldn't read the assembly description: check its brackets and quotes.", **_plain_words.detail_field(exc)}
            except ValueError as exc:
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
            except Exception as exc:
                _logger.exception("Unexpected error in add_assembly_part")
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Add an assembly joint"))
        def add_assembly_interface(
            assembly_json: str | dict[str, Any],
            part_a_id: str,
            part_b_id: str,
            joint_type: str = "clearance_fit",
            clearance_mm: float = 0.2,
            magnet_polarity_aligned: bool | None = None,
            fastener: dict[str, Any] | str | None = None,
            motion: dict[str, Any] | str | None = None,
            mechanism: dict[str, Any] | str | None = None,
            prints_separately: bool = False,
        ) -> dict:
            """Add a mating interface between two parts in an assembly.

            Defines how two parts connect (joint type and clearance),
            which is used during validation and clearance checking.  For
            screw/anchor-based joints, ``fastener`` may provide an
            explicit hardware spec so downstream manuals and BOM tools do
            not have to guess from clearance alone.  For a joint whose
            parts move after printing (a hinge, slider, ball or gear),
            ``motion`` records the axis and the range once, on the
            interface, so the joint's clearance is judged through its
            whole motion rather than at the pose as modelled.  When several
            joints move together (a crank turning cams, gears, a lever
            riding on a cam), ``mechanism`` says this joint's place in that:
            the driver, coupled to another joint, or the hinge of a part
            that rides on another.  ``compose_assembly_parts`` then plays
            the whole mechanism for Kiln's 3D stage.  The reply's
            ``interface`` is this joint's number, the number a later
            coupling names it by.

            Args:
                assembly_json: JSON string of the current assembly state.
                part_a_id: ID of the first part in the interface.
                part_b_id: ID of the second part in the interface.
                joint_type: Type of joint (default ``"clearance_fit"``):
                    ``"snap_fit"``, ``"press_fit"``, ``"interference_fit"``,
                    ``"clearance_fit"``, ``"loose"``, ``"tongue_groove"``,
                    ``"threaded"``, ``"glued"``, ``"magnetic"`` or
                    ``"heat_set_insert"``.  A screw into a brass insert is
                    two interfaces on the same two parts: ``"threaded"``
                    with the screw as ``fastener``, and
                    ``"heat_set_insert"`` with ``part_b_id`` the part the
                    insert is melted into.
                clearance_mm: Clearance gap in mm (default 0.2); for a round
                    joint, the difference between the two diameters.  For
                    ``"interference_fit"`` pass a NEGATIVE value (the
                    part is intentionally larger than its socket);
                    interference geometry is the entire point.
                magnet_polarity_aligned: Only meaningful when
                    ``joint_type == "magnetic"``.  ``True`` declares
                    the designer has confirmed which poles face each
                    other in each magnet pocket; ``None`` means
                    unknown.  Downstream tooling refuses to ship a
                    hand-wavy "make sure they pull together"
                    instruction when polarity is unknown.
                fastener: Optional FastenerSpec as a dict or JSON object
                    string.  Supported keys include ``size``, ``family``,
                    ``length_mm``, ``length_range_mm``, ``head_type``,
                    ``drive_type``, ``surface_type``,
                    ``quantity_per_interface``, ``notes``, ``driver``
                    (the driver the screw takes, as the kit's supplier
                    states it, e.g. ``"2 mm hex key"``) and ``product``
                    (the exact bought part: maker and part number).  On a
                    ``"heat_set_insert"`` or ``"magnetic"`` interface the
                    fastener names that hardware (``family``
                    ``"heat_set_insert"`` or ``"magnet"``) and may give
                    ``hole_diameter_mm`` and ``hole_depth_mm`` (the pocket
                    as drawn) and, for an insert, ``install_temp_c`` (the
                    iron temperature, one value or ``[low, high]``); an
                    assembly guide prints what is given.
                motion: Optional joint motion as a dict or JSON object
                    string, for a joint that moves after printing (part B
                    relative to part A, in the assembly's frame): ``kind``
                    (``"hinge"``, ``"slider"``, ``"ball"`` or ``"gear"``),
                    ``axis_point_mm`` (a point on the axis; a ball joint's
                    center), ``axis_direction`` (the axis as x, y, z),
                    ``range_min`` and ``range_max`` (degrees for a hinge,
                    ball or gear with 0 the pose as modelled, millimeters
                    for a slider), and optionally ``mating`` (the gap class
                    the clearance is judged in; follows the kind when
                    omitted), and ``continuous`` (``true`` for a hinge or
                    gear that turns without end, such as a crankshaft; its
                    range is 0 to 360).  Omit it for a joint that does not move.
                mechanism: Optional place of this joint in a mechanism, as a
                    dict or JSON object string; the joint must declare a
                    ``motion``.  One of:
                    ``{"driver": true}`` -- this is the joint that is turned
                    or pushed; every other moving joint follows it.  Declare
                    it before the others.  It runs through the joint's own
                    range, or ``"range": [low, high]`` to play a narrower one;
                    a ``continuous`` joint turns round and round.
                    ``{"coupled_to": <joint number>, "kind": "gear", "ratio":
                    <number>}`` -- this joint turns ``ratio`` times the named
                    joint (negative when it turns the other way, as an
                    external gear pair does); ``"kind": "rack"`` with
                    ``pitch_radius_mm`` or ``"kind": "screw"`` with
                    ``lead_mm`` joins a joint that turns and one that slides.
                    ``{"rests_on": "<part id>"}`` -- part B is held only by
                    this hinge and rides on the named part under its own
                    weight (a cam's lever, a pawl); optionally
                    ``bearing_radius_mm``, the radius of the hinge's pin.
                    Omit it for a joint that is not part of a mechanism.
                prints_separately: ``True`` when the two parts are printed
                    apart and put together by hand.  Their gap is then
                    checked as a fit to assemble (and, with ``motion``, to
                    keep moving) and never as two surfaces that could fuse
                    on the plate.  Leave ``False`` for a print-in-place joint.
            """
            try:
                from kiln.assembly import (
                    Assembly,
                    FastenerSpec,
                    JointMotion,
                    MatingInterface,
                )

                assembly = Assembly.from_dict(_assembly_state(assembly_json))
                fastener_spec = _parse_record_arg(fastener, FastenerSpec, "fastener")
                joint_motion = _parse_record_arg(motion, JointMotion, "motion")
                interface = MatingInterface(
                    part_a_id=part_a_id,
                    part_b_id=part_b_id,
                    joint_type=joint_type,
                    clearance_mm=clearance_mm,
                    magnet_polarity_aligned=magnet_polarity_aligned,
                    fastener_spec=fastener_spec,
                    motion=joint_motion,
                    prints_separately=bool(prints_separately),
                )
                assembly.interfaces.append(interface)
                index = len(assembly.interfaces) - 1
                _declare_mechanism_place(assembly, index, mechanism)
                return {"success": True, "data": assembly.to_dict(), "interface": index}
            except json.JSONDecodeError as exc:
                return {"success": False, "error": "Kiln couldn't read the assembly description: check its brackets and quotes.", **_plain_words.detail_field(exc)}
            except ValueError as exc:
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
            except Exception as exc:
                _logger.exception("Unexpected error in add_assembly_interface")
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Validate assembly"))
        def validate_assembly(
            assembly_json: str | dict[str, Any],
            *,
            printer_id: str | None = None,
        ) -> dict:
            """Validate an assembly for correctness and printability.

            Runs clearance checks and joint validations on the assembly,
            returning the validated assembly state with results populated.
            A joint whose interface declares a ``motion`` (see
            ``add_assembly_interface``) is swept through its range with its
            parts' own files: if the parts meet at some pose the joint fails,
            naming that pose and the range it moves freely, and parts
            modelled too close to move once printed fail it too.  The
            joint's ``motion_sweep`` carries the sweep; how far apart the
            parts run, in millimeters, is a Kiln Pro answer.

            Args:
                assembly_json: JSON string of the current assembly state.
                printer_id: Optional printer model id (e.g.
                    ``"bambu_a1"``).  With it, each joint that drives a
                    screw into a printed part gains a ``screw_hole`` block
                    (compensated hole diameter, thread engagement,
                    install-torque ceiling, lead-in chamfer) tuned for that
                    machine where Kiln has data, else a generic starting
                    point.  Omit it for the plain validation.
            """
            try:
                from kiln.assembly import Assembly
                from kiln.assembly import validate_assembly as _validate

                assembly = Assembly.from_dict(_assembly_state(assembly_json))
                validated = _validate(assembly, printer_id=printer_id)
                response = {"success": True, "data": validated.to_dict()}
                unnamed = [p.part_id for p in assembly.parts if not named(p.material)]
                if unnamed:
                    say_when_assumed(None, response, sentence=(
                        f"No plastic was named for {', '.join(unnamed)}, so Kiln assumed {ASSUMED}."))
                # Surface the heuristic-grade upgrade nudge when the assembly
                # carries a load-bearing signal: an engineering-grade material,
                # a structural joint (press-fit / threaded), or a screw driven
                # into a printed part.
                from kiln.load_bearing_detector import (
                    attach_load_bearing_nudge,
                    load_bearing_signal,
                )

                structural = any(
                    load_bearing_signal(material=p.material) for p in assembly.parts
                ) or any(
                    load_bearing_signal(joint_type=i.joint_type)
                    or (
                        i.fastener_spec is not None
                        and getattr(i.fastener_spec, "surface_type", None) == "printed"
                    )
                    for i in assembly.interfaces
                )
                if structural:
                    attach_load_bearing_nudge(response, force=True)
                return response
            except json.JSONDecodeError as exc:
                return {"success": False, "error": "Kiln couldn't read the assembly description: check its brackets and quotes.", **_plain_words.detail_field(exc)}
            except Exception as exc:
                _logger.exception("Unexpected error in validate_assembly")
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Check assembly clearances"))
        def check_assembly_clearances(
            assembly_json: str | dict[str, Any],
            default_clearance_mm: float = 0.2,
        ) -> dict:
            """Check clearances between all mating parts in an assembly.

            Returns a list of clearance check results indicating whether
            each interface meets its clearance requirements.

            Args:
                assembly_json: JSON string of the current assembly state.
                default_clearance_mm: Default clearance gap in mm to use
                    when an interface does not specify one (default 0.2).
            """
            try:
                from kiln.assembly import Assembly, check_all_clearances

                assembly = Assembly.from_dict(_assembly_state(assembly_json))
                checks = check_all_clearances(
                    assembly,
                    default_clearance_mm=default_clearance_mm,
                )
                return {
                    "success": True,
                    "data": [c.to_dict() for c in checks],
                }
            except json.JSONDecodeError as exc:
                return {"success": False, "error": "Kiln couldn't read the assembly description: check its brackets and quotes.", **_plain_words.detail_field(exc)}
            except Exception as exc:
                _logger.exception("Unexpected error in check_assembly_clearances")
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=creates("Compose assembly into one file"))
        def compose_assembly_parts(
            assembly_json: str | dict[str, Any],
            output_path: str,
            guide_steps: list[dict[str, Any]] | None = None,
        ) -> dict:
            """Compose all assembly parts into a single output STL file.

            Merges the individual part meshes according to their
            positions and writes the combined model to ``output_path``.
            Joints declared with a ``motion`` are kept beside the file, so
            Kiln's 3D stage can play each one through its range and show
            where its parts meet; the reply's ``joints`` says, per joint,
            whether it binds and the sentence to tell the person.  A
            mechanism declared on the joints (``add_assembly_interface``'s
            ``mechanism``) is played through its cycle and kept beside the
            file too, so the stage plays every part together; the reply's
            ``mechanism`` says whether it plays (``playable``), the sentence
            to tell the person (``says``) and how many places parts meet
            (``clashes``).  When motion that played beside this file
            before this make no longer does, the reply's
            ``motion_taken_back`` lists why, one sentence each; tell the
            person.  Which
            triangles are each part, and which parts come off the printer
            as one piece, are kept too; the reply's ``assembly`` says how
            many pieces there are, why parts were kept together and, under
            ``take_apart``, how many pieces have a way to come apart on
            record (``stays_put`` is the one the others come off), or why
            the pieces are not known (tell the person that sentence).  For a
            kit of more than one piece ``assembly.record`` is the record
            itself; pass it as ``assembly_record`` when making an assembly
            guide for the kit, so the guide's pictures come apart the same
            way.

            Args:
                assembly_json: JSON string of the current assembly state.
                output_path: File path where the composed STL will be written.
                guide_steps: Optional steps of an assembly guide for these
                    parts, each ``{"part": <part id>, "direction": [x, y, z]
                    or null, "step": <number>}``: the direction the part
                    travels into place and the step that places it.  Kept
                    beside the file, so the stage takes the design apart
                    the way the guide puts it together; the reply's
                    ``assembly.guide_kept`` says whether they were kept.
            """
            import kiln.server as _srv
            if err := _srv._check_auth("generate"):
                return err

            try:
                from kiln.assembly import Assembly, compose_assembly

                assembly = Assembly.from_dict(_assembly_state(assembly_json))
                result = compose_assembly(assembly, output_path)
                if guide_steps and isinstance(result.get("assembly"), dict):
                    from kiln import assembly_stage

                    result["assembly"]["guide_kept"] = assembly_stage.attach_guide(output_path, list(guide_steps))
                response = {"success": True, "data": result}
                # Assemblies are legitimately multi-body, but parts that
                # TOUCH (or all but touch) are not assembled — they are
                # unfused pieces that will print as separate shells.
                from kiln.fusion_check import attach_fusion_report

                response = attach_fusion_report(response, output_path)
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(
                        response, level="quick", source_path=output_path,
                    )
                except ImportError:
                    return response
            except json.JSONDecodeError as exc:
                return {"success": False, "error": "Kiln couldn't read the assembly description: check its brackets and quotes.", **_plain_words.detail_field(exc)}
            except Exception as exc:
                _logger.exception("Unexpected error in compose_assembly_parts")
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Recommend joint clearance"))
        def get_joint_recommendation(
            joint_type: str,
            material_a: str = "PLA",
            material_b: str = "PLA",
            *,
            printer_id: str | None = None,
            mating: str | None = None,
        ) -> dict:
            """Get recommended clearance settings for a joint type and material pairing.

            Returns clearance recommendations based on the joint type
            and the materials of the two mating parts.  When
            ``printer_id`` is supplied AND kiln-pro is installed, the
            response narrows the clearance range using the user's
            calibration for that printer and attaches a
            ``calibration_used`` block documenting the source.

            Args:
                joint_type: Type of joint (e.g. ``"clearance_fit"``,
                    ``"press_fit"``, ``"snap_fit"``).
                material_a: Material of the first part (default ``"PLA"``).
                material_b: Material of the second part (default ``"PLA"``).
                printer_id: Optional printer identifier (e.g.
                    ``"bambu_a1"``).  For a joint whose parts MOVE, omitting
                    it resolves the user's active printer rather than
                    answering generically — pass it only to ask about a
                    machine that is not the one they are set up on.  For
                    every other joint type, omitting it answers with the
                    generic range.
                mating: Optional shape hint for joints whose parts MOVE
                    against each other (``"clearance_fit"``, ``"loose"``):
                    ``"pin_in_bore"`` for a shaft or pin turning in a hole,
                    ``"slot"`` for a tongue sliding in a groove,
                    ``"planar_face"`` for two flat faces sliding, or
                    ``"gear_flank"`` for meshing teeth.  Omitted, the
                    round-joint case is assumed, the reading that errs loose
                    rather than tight.  Ignored for joints that do not move.
            """
            try:
                from kiln.assembly import get_clearance_recommendation

                result = get_clearance_recommendation(
                    joint_type,
                    material_a,
                    material_b,
                    printer_id=printer_id,
                    mating=mating,
                )
                response = {"success": True, "data": result}
                # Nudge toward engineering-grade math when the pairing carries
                # a load-bearing signal (engineering material or a structural
                # joint); stay silent on cosmetic PLA clearance / snap fits.
                from kiln.load_bearing_detector import (
                    attach_load_bearing_nudge,
                    is_engineering_material,
                )

                eng_mat = (
                    material_a if is_engineering_material(material_a) else material_b
                )
                return attach_load_bearing_nudge(
                    response, material=eng_mat, joint_type=joint_type,
                )
            except Exception as exc:
                _logger.exception("Unexpected error in get_joint_recommendation")
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        _logger.debug("Registered assembly tools")


def _declare_mechanism_place(assembly: Any, index: int, place: Any) -> None:
    """Record joint *index*'s place in the assembly's mechanism: the driver,
    a coupling to another joint, or the hinge of a part that rides on
    another.  Raises ``ValueError`` with the sentence for the caller; the
    record is judged whole (:meth:`kiln.assembly.Mechanism.problems`) so a
    declaration that cannot be is refused here, not at compose."""
    from kiln.assembly import Coupling, Follower, Mechanism

    if place is None or (isinstance(place, str) and not place.strip()):
        return
    if isinstance(place, str):
        try:
            place = json.loads(place)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid mechanism JSON: {exc}") from exc
    if not isinstance(place, dict):
        raise ValueError("mechanism must be a JSON object or JSON object string")
    motion = assembly.interfaces[index].motion
    if motion is None:
        raise ValueError("A joint with a place in a mechanism must declare its motion.")
    roles = [
        key for key in ("driver", "coupled_to", "rests_on")
        if place.get(key) is not None and place.get(key) is not False and place.get(key) != ""
    ]
    if len(roles) != 1:
        raise ValueError(
            'mechanism names one place for this joint: {"driver": true}, '
            '{"coupled_to": <joint number>, ...} or {"rests_on": "<part id>"}.'
        )
    role = roles[0]
    current = assembly.mechanism
    if role == "driver":
        if current is not None:
            raise ValueError(f"This assembly's mechanism already has a driver: joint {current.driver}.")
        span = place.get("range")
        if span is not None and (not isinstance(span, (list, tuple)) or len(span) != 2):
            raise ValueError('A driver\'s "range" is two numbers: [low, high].')
        continuous = bool(motion.continuous) and span is None
        assembly.mechanism = Mechanism(
            driver=index,
            continuous=continuous,
            driver_range=None if continuous else (
                (float(span[0]), float(span[1])) if span is not None else (motion.range_min, motion.range_max)
            ),
        )
    else:
        if current is None:
            raise ValueError(
                'Declare the mechanism\'s driver first: add the joint that is turned with mechanism={"driver": true}.'
            )
        if role == "coupled_to":
            other = place["coupled_to"]
            if not isinstance(other, int) or isinstance(other, bool):
                raise ValueError('"coupled_to" is the number of the joint this one moves with.')

            def number(key: str) -> float | None:
                return None if place.get(key) is None else float(place[key])

            current.couplings.append(Coupling(
                kind=str(place.get("kind") or "gear"), a=other, b=index,
                ratio=number("ratio"), pitch_radius_mm=number("pitch_radius_mm"), lead_mm=number("lead_mm"),
            ))
        else:
            radius = place.get("bearing_radius_mm")
            current.followers.append(Follower(
                interface=index, rests_on=str(place["rests_on"]),
                bearing_radius_mm=None if radius is None else float(radius),
            ))
    problems = assembly.mechanism.problems(assembly.interfaces)
    if problems:
        raise ValueError(f"The mechanism cannot be declared this way: {problems[0]}.")


def _parse_record_arg(value: Any, record_cls: Any, label: str) -> Any | None:
    """Parse an optional MCP object argument (``fastener``, ``motion``)
    into its record class through that class's ``from_dict``.

    MCP clients vary: some send nested JSON objects, others send JSON as
    a string because their schema layer only exposes primitive
    arguments.  Accept both shapes and fail clearly for anything else.
    """
    if value is None:
        return None
    if isinstance(value, str):
        if not value.strip():
            return None
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Kiln couldn't read `{label}`: check its brackets and quotes.") from exc
    if not isinstance(value, dict):
        raise ValueError(f"`{label}` must be a set of named values.")
    return record_cls.from_dict(value)


plugin = _AssemblyToolsPlugin()
