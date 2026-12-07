"""Thicken a part from its CAD file: every surface moved out, holes kept at size.

Walls grow by the asked amount on every face; a wall beside a held hole grows
on its outer side only.  Round holes keep their size:

* a hole whose rims are sharp edges is held in place while everything else moves;
* a hole with a rounded rim moves with the rest and is cut back to its own
  diameter afterwards, through an open end or down to where a blind floor now
  sits.

Slots, vents and cutouts that are not round move like any other face, and the
reply says so with the outside size.

The kernel runs in a child interpreter (:mod:`kiln.child_interpreter`) with a
time limit.  This file is that child's script too; shared kernel calls live in
:mod:`kiln.cad_kernel`.
"""

from __future__ import annotations

import json
import math
import os
import sys
from typing import Any

#: The kernel's tolerance for the offset itself, mm.
_OFFSET_TOLERANCE_MM = 1e-4
#: Seconds the child may run before it is stopped.
_CHILD_TIMEOUT_S = 180
#: How far the box's growth may differ from twice the amount before the result is refused, mm.
_GROWTH_TOLERANCE_MM = 1e-3
#: How far past a hole's end the probe looks to tell open from closed, mm.
_END_PROBE_MM = 0.2
#: Extra length an open-ended re-cut carries past the moved surface, mm.
_RECUT_MARGIN_MM = 0.1
#: A re-cut bore is this much over its old radius, mm.
_RECUT_OVERSIZE_MM = 0.005


class CadOffsetError(RuntimeError):
    """The kernel could not thicken this solid; the message says why."""


def offset_step(
    step_path: str,
    output_stl: str,
    *,
    amount_mm: float,
    keep_hole_size: bool = True,
    output_step: str | None = None,
) -> dict[str, Any]:
    """Thicken the solid in *step_path* by *amount_mm* per surface; write *output_stl*
    (and the thickened CAD to *output_step*).

    Returns the kernel's own account: holes held and re-cut (diameters, mm),
    the growth of each axis, whether the result is a valid solid.  Raises
    :class:`CadOffsetError` when the kernel fails, times out, or produces a
    solid whose outside did not move as asked.
    """
    from kiln.child_interpreter import run_in_child
    from kiln.step_import import _OCP_ANGULAR_DEFLECTION, _OCP_LINEAR_DEFLECTION

    request = {
        "step": os.path.abspath(step_path),
        "out": os.path.abspath(output_stl),
        "out_step": os.path.abspath(output_step) if output_step else None,
        "amount": float(amount_mm),
        "keep_holes": bool(keep_hole_size),
        "linear": _OCP_LINEAR_DEFLECTION,
        "angular": _OCP_ANGULAR_DEFLECTION,
    }
    return run_in_child(__file__, request, timeout_s=_CHILD_TIMEOUT_S, what="the CAD kernel", error=CadOffsetError)


# ---------------------------------------------------------------------------
# The child: everything below runs in its own interpreter.
# ---------------------------------------------------------------------------


def _child(request: dict[str, Any]) -> dict[str, Any]:
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepOffset import BRepOffset_MakeOffset, BRepOffset_Skin
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.GeomAbs import GeomAbs_Intersection
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt, gp_Vec
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE
    from OCP.TopExp import TopExp

    from kiln import cad_kernel as k

    solid, why_not = k.read_one_solid(request["step"], verb="thickens")
    if solid is None:
        return {"refused": why_not}

    amount = request["amount"]
    holes = k.full_cylinders(solid, concave=True) if request["keep_holes"] else []
    edges_to_faces = k.ancestor_map()
    TopExp.MapShapesAndAncestors_s(solid, TopAbs_EDGE, TopAbs_FACE, edges_to_faces)
    held = [h for h in holes if _rims_are_sharp(h, edges_to_faces)]
    recut = [h for h in holes if h not in held]

    maker = BRepOffset_MakeOffset()
    maker.Initialize(solid, amount, _OFFSET_TOLERANCE_MM, BRepOffset_Skin, False, False, GeomAbs_Intersection, False, False)
    for hole in held:
        for face in hole["faces"]:
            maker.SetOffsetOnFace(face, 0.0)
    maker.MakeOffsetShape()
    if not maker.IsDone():
        return {"refused": f"the CAD kernel could not offset this solid (error {maker.Error()})"}
    result = maker.Shape()

    for hole in recut:
        start, end = _recut_span(solid, hole, amount)
        axis_point = gp_Pnt(*hole["origin"]).Translated(gp_Vec(*hole["axis"]).Multiplied(start))
        # A hair over the old radius, so the re-cut bore leaves a clean rim.
        bore = BRepPrimAPI_MakeCylinder(
            gp_Ax2(axis_point, gp_Dir(*hole["axis"])), hole["radius"] + _RECUT_OVERSIZE_MM, end - start,
        ).Shape()
        cut = BRepAlgoAPI_Cut(result, bore)
        cut.Build()
        result = cut.Shape()

    before, after = _box(solid), _box(result)
    growth = [round((after[i + 3] - after[i]) - (before[i + 3] - before[i]), 4) for i in range(3)]
    if any(abs(g - 2 * amount) > _GROWTH_TOLERANCE_MM for g in growth):
        return {"refused": f"the outside grew {', '.join(f'{g:g}' for g in growth)} mm instead of {2 * amount:g} on every axis: a face did not move"}

    # Lifted so the thickened part sits where the original sat.
    from OCP.BRepBuilderAPI import BRepBuilderAPI_Transform
    from OCP.gp import gp_Trsf

    lift = gp_Trsf()
    lift.SetTranslation(gp_Vec(0.0, 0.0, before[2] - after[2]))
    result = BRepBuilderAPI_Transform(result, lift, True).Shape()

    if not k.write_stl(result, request["out"], linear=request["linear"], angular=request["angular"]):
        return {"refused": "the thickened part could not be written"}
    if request.get("out_step"):
        k.write_step(result, request["out_step"])
    return {
        # How far the thickened solid was lifted to sit where the part sat.
        "lift_mm": before[2] - after[2],
        "holes_held_mm": sorted(round(2 * h["radius"], 3) for h in held),
        "holes_recut_mm": sorted(round(2 * h["radius"], 3) for h in recut),
        "growth_mm": growth,
        "valid_solid": bool(BRepCheck_Analyzer(result).IsValid()),
    }


def _box(shape: Any) -> tuple[float, ...]:
    from kiln import cad_kernel as k

    return k.box(shape)


def _rims_are_sharp(hole: dict[str, Any], edges_to_faces: Any, tangent_deg: float = 2.0) -> bool:
    """True when every edge of the hole meets its neighbour at an angle (no rounding)."""
    from OCP.BRep import BRep_Tool
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.GeomAPI import GeomAPI_ProjectPointOnSurf

    from kiln import cad_kernel as k

    def normal_at(face: Any, point: Any) -> Any:
        u, v = GeomAPI_ProjectPointOnSurf(point, BRep_Tool.Surface_s(face)).LowerDistanceParameters()
        return k.outward_normal(face, u, v)[1]

    for face in hole["faces"]:
        for edge in k.subshapes(face, "edge"):
            if BRep_Tool.Degenerated_s(edge):
                continue
            others = [
                k.as_face(f) for f in edges_to_faces.FindFromKey(edge)
                if not any(f.IsSame(h) for h in hole["faces"])
            ]
            curve = BRepAdaptor_Curve(edge)
            for t in (0.25, 0.5, 0.75):
                point = curve.Value(curve.FirstParameter() + t * (curve.LastParameter() - curve.FirstParameter()))
                mine = normal_at(face, point)
                for other in others:
                    cosine = max(-1.0, min(1.0, mine.Dot(normal_at(other, point))))
                    if math.degrees(math.acos(cosine)) < tangent_deg:
                        return False
    return True


def _recut_span(solid: Any, hole: dict[str, Any], amount: float) -> tuple[float, float]:
    """Where along its axis a moved hole is cut back to size: (start, end)."""
    from OCP.BRepClass3d import BRepClass3d_SolidClassifier
    from OCP.gp import gp_Dir, gp_Pnt, gp_Vec
    from OCP.TopAbs import TopAbs_IN

    origin, axis = gp_Pnt(*hole["origin"]), gp_Vec(*hole["axis"])
    along = []
    for face in hole["faces"]:
        x0, y0, z0, x1, y1, z1 = _box(face)
        along += [gp_Vec(origin, gp_Pnt(x, y, z)).Dot(axis) for x in (x0, x1) for y in (y0, y1) for z in (z0, z1)]
    t0, t1 = min(along), max(along)
    radius = hole["radius"]
    reference = gp_Dir(1, 0, 0) if abs(axis.X()) < 0.9 else gp_Dir(0, 1, 0)
    u = axis.Crossed(gp_Vec(reference)).Normalized()
    w = axis.Crossed(u)

    def inside(t: float, r: float) -> bool:
        centre = origin.Translated(axis.Multiplied(t))
        ring = [centre] + [
            centre.Translated(u.Multiplied(r * math.cos(a)) + w.Multiplied(r * math.sin(a)))
            for a in (2 * math.pi * k / 12 for k in range(12))
        ]
        return any(BRepClass3d_SolidClassifier(solid, p, 1e-6).State() == TopAbs_IN for p in ring)

    ends = []
    for t, sign in ((t0, -1.0), (t1, 1.0)):
        if inside(t + sign * _END_PROBE_MM, 0.9 * radius):
            ends.append(t - sign * (amount - 0.01))  # a floor: it moved `amount` into the hole
        else:
            k = 0.01
            while k < 30.0 and inside(t + sign * k, radius + amount):
                k += 0.05
            ends.append(t + sign * (k + amount + _RECUT_MARGIN_MM))
    return ends[0], ends[1]


if __name__ == "__main__":
    with open(sys.argv[1], encoding="utf-8") as fh:
        print(json.dumps(_child(json.load(fh))))
