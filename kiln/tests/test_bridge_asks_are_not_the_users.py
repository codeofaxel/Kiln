"""Every bridge's ask of Kiln's servers says the person did not make it.

A bridge (``kiln/_pro_*_bridge.py``) fetches something extra on its own --
the motion plan behind a home, the blade status behind a pre-flight, the
cost intelligence behind an estimate -- so a signed-out install refusing it
is not a person reaching for a feature.  ``kiln.daily_stats.record_account_wall``
counts exactly that reach, so every served call a bridge makes passes
``_asked_by_user=False`` and :func:`kiln.server._pro_api_call` skips the
count.  This pins the wiring for every bridge that asks the servers, a new
one included, and :class:`TestTheFlag` pins what the flag does.

A bridge that carries the person's OWN request -- it runs only because they
asked for exactly what it fetches -- says so with ``_asked_by_user=True`` and
is named in :data:`_PERSONS_OWN_ASK` with the reason.  Either way the flag is
written out: a bridge never leaves who asked to the default.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

_PACKAGE = Path(__file__).resolve().parent.parent / "src" / "kiln"
_BRIDGES = sorted(_PACKAGE.glob("_pro_*_bridge.py"))


def _served_calls(path: Path) -> list[ast.Call]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (getattr(node.func, "id", None) or getattr(node.func, "attr", None)) == "_pro_api_call"
    ]


#: The bridges that ask Kiln's servers.  The others (the fault and guide
#: bridges) answer only from kiln-pro on this computer and send nothing.
_SERVED = sorted(path for path in _BRIDGES if _served_calls(path))

#: Bridges whose served call IS the person's ask, with why.
_PERSONS_OWN_ASK = {
    "_pro_limits_bridge": (
        "runs only when the person runs the design-limits lesson in printer_bench; "
        "the test print and what they read off it are what they reached for"
    ),
    "_pro_environment_bridge": (
        "runs only when the person asks check_material_environment whether a material "
        "suits where a part will live; that answer is the feature they reached for"
    ),
    "_pro_material_rules_bridge": (
        "runs only when the person names the rules on check_material_environment; "
        "the per-requirement verdict is the feature they reached for"
    ),
    "_pro_adaptive_bridge": (
        "runs only when the person asks an adaptive slicing tool for a plan, a "
        "material's settings or the materials Kiln tunes; the tuned answer is what "
        "they reached for"
    ),
    "_pro_fleet_materials_bridge": (
        "runs only when the person asks a material inventory door about several "
        "machines on Kiln Business; the cross-machine answer is what they reached for"
    ),
    "_pro_substitution_bridge": (
        "runs only when the person asks find_material_substitute or "
        "get_best_material_substitute; the ranked substitutes are the feature they reached for"
    ),
    "_pro_material_pick_bridge": (
        "runs only when the person asks what material a part should be "
        "(recommend_design_material, or an analysis of what a part needs); the "
        "pick is the feature they reached for"
    ),
    "_pro_routing_bridge": (
        "runs only when the person asks recommend_material for a material or "
        "list_available_materials for the list; the answer is what they reached for"
    ),
    "_pro_orientation_bridge": (
        "runs only when the person asks how to lay a part on the bed, on a plan "
        "that includes Kiln Pro; the ranking is the feature they reached for"
    ),
    "_pro_recovery_bridge": (
        "runs only when the person asks what to do about a failed print (a recovery "
        "plan, a fix plan, a failure analysis), on a plan that includes Kiln Pro; the "
        "plan is the feature they reached for"
    ),
    "_pro_speed_plan_bridge": (
        "asked only when a slice is asked for with speed_by_height=\"kiln\", or a running print's "
        "schedule with run_speed_schedule(\"kiln\"): the person asked Kiln to choose the speeds, "
        "which is exactly what this fetches"
    ),
    "_pro_load_bridge": (
        "runs only when the person asks estimate_structural_load for a part at "
        "Kiln Pro; the part's load figure is the feature they reached for"
    ),
    "_pro_ams_bridge": (
        "runs only when the person asks ams_filament_drying to START the dryer, and "
        "the start is refused without the check, so a signed-out refusal is the "
        "person meeting the sign-in wall"
    ),
    "_pro_mechanism_bridge": (
        "runs only when the person composes an assembly whose record declares a "
        "mechanism; the played mechanism is what that compose was asked to keep"
    ),
    "_pro_relief_bridge": (
        "runs only when the person presses a photo into a part in a photo style; "
        "the sculpted relief is the decoration they asked for"
    ),
    "_pro_fetch_bridge": (
        "runs only when the person asks fetch_from_printer to copy a printer's files; "
        "which files to copy is the answer they reached for"
    ),
}


#: Bridges whose one served call serves BOTH kinds of ask, and so forward the
#: flag the caller settled instead of stating one: the decoration bridge
#: carries a person's iterate / rollback / history (True, from the library's
#: tools) and the print-outcome record made on the way to something else
#: (False, from the learning tools).  The flag is the caller's parameter by
#: name, never a default, so the AST check below still sees who said it.
_CALLER_DECIDES = {
    "_pro_decoration_bridge": "asked_by_user",
    # The material record bridge carries a lookup the person made of one
    # material (True: get_material_properties, the comparison) and a read on
    # the way to something else (False: the gluing word in a recommendation).
    "_pro_material_properties_bridge": "asked_by_user",
    # The fleet fill bridge carries the person's own plan of copies across
    # their printers (True, from plan_multi_copy_split) and the queue's
    # question about a plate of that run that failed (False, from the
    # scheduler: nobody reached for anything when a plate failed at 3 am).
    "_pro_fleet_fill_bridge": "asked_by_user",
    # The goal-filament bridge carries a print a door named the goal for
    # (True: the person asked to print the goal's part and waits on the reply)
    # and a start nobody waits on (False: Kiln's own record of the filament).
    "_pro_goal_material_bridge": "waited",
    # The goal bridge carries a make that names the person's saved goal
    # (True: adding the model to it is what the make was asked to do) and a
    # goal Kiln opens or finds on its own for a model from outside (False).
    "_pro_goal_bridge": "asked_by_user",
    # The finishing bridge carries the guide the person asked
    # get_post_processing_guide for (True) and the strengthening tips the
    # diagnostic fetches on its own (False).
    "_pro_finishing_bridge": "asked_by_user",
    # The spool swap bridge carries a slice the person asked to swap spools
    # in (True) and the plan a one-color slice for a one-spool printer
    # fetches on its own (False).
    "_pro_color_swap_bridge": "asked_by_person",
    # The on-the-plate bridge carries a check a door asks directly (True: the
    # structural analysis, the design check, the stability check) and the
    # brief ask the printability report and the print pipeline make on the
    # way to a slice or a print (False).
    "_pro_stands_bridge": "asked_by_user",
}

#: Bridges with more than one served call where the calls answer differently,
#: keyed by the name each call passes as its tool (its first argument): who
#: asked, and why.
_PER_CALL = {
    "_pro_material_pairing_bridge": {
        # The pairing verdict is what the person asked check_multi_material_pairing for.
        "WIRE_TOOL": True,
        # The multi-material check is fetched on the way to a compose or a print.
        "MIX_TOOL": False,
    },
    "_pro_assembly_bridge": {
        # The joint sweep IS the check the person asked for when they
        # validate or compose an assembly, and the parts' files are theirs.
        "JOINT_SWEEP_TOOL": True,
        # Kiln Pro's answers for each joint are fetched on Kiln's own.
        "tool": False,
    },
}


def test_every_served_bridge_on_disk_is_seen():
    assert {path.stem for path in _SERVED} >= {
        "_pro_cost_bridge",
        "_pro_cutter_bridge",
        "_pro_motion_bridge",
        "_pro_nozzle_bridge",
        "_pro_placement_bridge",
    }, [path.stem for path in _SERVED]


@pytest.mark.parametrize("path", _SERVED, ids=lambda p: p.stem)
def test_a_bridge_never_counts_its_ask_as_a_persons(path):
    for call in _served_calls(path):
        flags = [kw.value for kw in call.keywords if kw.arg == "_asked_by_user"]
        assert len(flags) == 1, f"{path.name}:{call.lineno} does not say who asked"
        flag = flags[0]
        if path.stem in _CALLER_DECIDES:
            assert isinstance(flag, ast.Name) and flag.id == _CALLER_DECIDES[path.stem], (
                f"{path.name}:{call.lineno} must forward the caller's {_CALLER_DECIDES[path.stem]!r}"
            )
            continue
        if path.stem in _PER_CALL:
            sent = getattr(call.args[0], "id", None) if call.args else None
            assert sent in _PER_CALL[path.stem], (
                f"{path.name}:{call.lineno} sends {sent!r}, which no row of _PER_CALL decides"
            )
            expected = _PER_CALL[path.stem][sent]
        else:
            expected = path.stem in _PERSONS_OWN_ASK
        assert isinstance(flag, ast.Constant) and flag.value is expected, (
            f"{path.name}:{call.lineno} must pass _asked_by_user={expected}"
        )


def test_every_named_own_ask_is_a_served_bridge():
    served = {path.stem for path in _SERVED}
    assert set(_PERSONS_OWN_ASK) <= served
    assert set(_CALLER_DECIDES) <= served
    assert set(_PER_CALL) <= served
    assert not set(_CALLER_DECIDES) & set(_PERSONS_OWN_ASK)
    assert not set(_PER_CALL) & (set(_CALLER_DECIDES) | set(_PERSONS_OWN_ASK))


def test_every_per_call_row_names_a_call_the_bridge_makes():
    for stem, rows in _PER_CALL.items():
        path = _PACKAGE / f"{stem}.py"
        sent = {getattr(call.args[0], "id", None) for call in _served_calls(path) if call.args}
        assert set(rows) == sent, (stem, sorted(rows), sorted(s for s in sent if s))


class TestTheFlag:
    """A signed-out install still gets the honest refusal, but an ask nobody
    made is not counted as a person reaching for the feature: the
    account-wall counter means a person asked
    (``kiln.daily_stats.record_account_wall``)."""

    def test_an_unasked_call_is_not_counted_as_an_account_wall(self, tmp_path, monkeypatch):
        import kiln.daily_stats as stats
        from kiln.server import _pro_api_call

        monkeypatch.setenv("KILN_AUTH_HOME", str(tmp_path))
        monkeypatch.delenv("KILN_API_URL", raising=False)
        monkeypatch.delenv("KILN_LICENSE_KEY", raising=False)
        counted: list[str] = []
        monkeypatch.setattr(stats, "record_account_wall", counted.append)

        quiet = _pro_api_call("cutter_wear_status", _asked_by_user=False, printer_id="default")
        assert quiet["code"] == "KILN_ACCOUNT_NOT_PAIRED"
        assert counted == []

        _pro_api_call("cutter_wear_status", printer_id="default")
        assert counted == ["cutter_wear_status"]
