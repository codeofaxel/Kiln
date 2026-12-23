"""Only the person's own yes starts a recovery, and only onto its own part.

The rule.  A recovery is a file Kiln made to pick a stopped print up again on
the part still on the plate.  It starts only while Kiln's plate record holds
that one part and the person says yes to that print themselves: a bed that
cooled can let the part come loose, and they are the one who says it has
not.  Nothing else Kiln learns about the plate starts one.  A look through
the camera, with any verdict and by any judge, and every other write of the
plate record can hold a recovery or drop it, and never start it.

Found from the code, so a new way in is judged the day it is written:

* every function of :mod:`kiln.plate_state` that writes the plate store
  (``_write_state`` or ``_write_store``, directly or through another of its
  functions), each applied to a held recovery in every way it can be called,
  alone and followed by every other;
* every verdict a look can record (``SEEN_VERDICTS``), and a person's own
  word, through the registered ``look_at_plate`` tool;
* every clearance a start can carry (each ``SOURCE_*`` the consent modules
  define), and none;
* every function in Kiln that asks the recovery hold (``start_hold``,
  ``start_refusal``), directly or through a function beside it, which asks
  it whatever the plate record says: no way out before the question on a
  test of whether the plate is occupied or clear.

After any write, or any run of two, a recovery starts on a clearance only if
it started on that clearance before, and on no clearance but the person's
own yes.
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import ModuleType

import pytest

import kiln
from kiln import plate_state, print_consent, print_signoff, resume_provenance
from kiln.plate_state import PlateJob
from tests.test_a_look_never_starts_a_recovery import (  # noqa: F401 -- fixtures
    JOB,
    _recovery,
    look_at_plate,
    machine,
)

OTHER = "bracket.gcode"


# ---------------------------------------------------------------------------
# What a start can carry, and the decision it meets
# ---------------------------------------------------------------------------


def _sources() -> list[str | None]:
    """Every clearance a start can carry, read from the consent modules, and
    a start that carries none."""
    found: set[str] = set()
    for module in (print_consent, print_signoff):
        found |= {
            value for name, value in vars(module).items()
            if name.startswith("SOURCE_") and isinstance(value, str) and value
        }
    return [None, *sorted(found)]


def _startable(adapter, file_name: str) -> frozenset[str | None]:
    """The clearances *file_name* would start on, as the plate stands."""
    out: set[str | None] = set()
    for source in _sources():
        print_signoff.clear()
        if source is not None:
            print_signoff.grant("start_print", file_name, "garage", source=source)
        if plate_state.start_hold(adapter, file_name=file_name) is None:
            out.add(source)
    print_signoff.clear()
    return frozenset(out)


def _only_stops(before: frozenset, after: frozenset, what: str) -> list[str]:
    """What is wrong when *after* lets a start through that *before* held,
    or lets one through on anything but the person's own yes."""
    found = []
    if grew := after - before:
        found.append(f"{what} started the recovery on {sorted(map(str, grew))}, which held it before")
    if loose := {s for s in after if s not in resume_provenance.PERSON_SOURCES}:
        found.append(f"{what} lets the recovery start on {sorted(map(str, loose))}, which is not the person's yes")
    return found


# ---------------------------------------------------------------------------
# Every write of the plate store
# ---------------------------------------------------------------------------


def _module_tree(module: ModuleType) -> ast.Module:
    return ast.parse(Path(module.__file__).read_text(encoding="utf-8"))


def _store_writers() -> set[str]:
    """Every function of plate_state that writes a plate row (reaches
    ``_write_state``, directly or through another of its own functions),
    and every one that writes the store itself (calls ``_write_store``).
    A function that reaches the store only through one of these is judged
    by that one's rows."""
    tree = _module_tree(plate_state)
    calls: dict[str, set[str]] = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            calls[node.name] = {
                n.func.id for n in ast.walk(node) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
            }
    rows = {"_write_state"}
    changed = True
    while changed:
        changed = False
        for name, called in calls.items():
            if name not in rows and called & rows:
                rows.add(name)
                changed = True
    store = {name for name, called in calls.items() if "_write_store" in called}
    return (rows | store) - {"_write_state", "_write_store"}


def _frame_handed_over(adapter) -> None:
    plate_state.hand_over_frame(adapter, plate_state.look(adapter))


#: Every way each writer can be called against the machine.  A writer the
#: census finds with no row here fails; so does a row for one it no longer
#: finds.
WRITES: dict[str, list[tuple[str, object]]] = {
    "mark_occupied": [
        ("a print seen ending", lambda m: plate_state.mark_occupied(m, None)),
        ("the same part again", lambda m: plate_state.mark_occupied(m, PlateJob(file=JOB))),
        ("another part in its place", lambda m: plate_state.mark_occupied(m, PlateJob(file=OTHER))),
        ("another part beside it", lambda m: plate_state.mark_occupied(m, PlateJob(file=OTHER), keep_previous=True)),
    ],
    "mark_occupied_by_start": [
        ("Kiln starts the same print", lambda m: plate_state.mark_occupied_by_start(m, JOB)),
        ("Kiln starts another print", lambda m: plate_state.mark_occupied_by_start(m, OTHER)),
        ("Kiln starts one beside it", lambda m: plate_state.mark_occupied_by_start(m, OTHER, beside=True)),
    ],
    "mark_clear": [
        (f"a person says clear ({source})", lambda m, s=source: plate_state.mark_clear(m, s))
        for source in (*plate_state.PERSON_SOURCES, "bench")
    ],
    "say_clear": [
        ("an assistant's flag", lambda m: plate_state.say_clear(m, note="flag")),
        ("their answer passed on", lambda m: plate_state.say_clear(m, words="yes", note="bench")),
    ],
    "mark_from_camera": [
        (f"a look: {seen} by {judge}", lambda m, s=seen, j=judge: plate_state.mark_from_camera(m, seen=s, judged_by=j))
        for seen in plate_state.SEEN_VERDICTS
        for judge in plate_state.CAMERA_JUDGES
    ],
    "mark_unknown": [("the record is reset", lambda m: plate_state.mark_unknown(m, "reset"))],
    "forget_file": [("the print is not kept", lambda m: plate_state.forget_file({JOB}))],
    "remember_camera": [("a camera is remembered", lambda m: plate_state.remember_camera(m, "printer"))],
    "keep_catalog_word": [("a catalog word is kept", lambda m: plate_state.keep_catalog_word("kilntest", "fitted"))],
    "hand_over_frame": [("a frame is handed over", _frame_handed_over)],
    "_remember_frame": [("the bed is looked at before the person is asked", plate_state.look_before_asking)],
    "mark_person_says_not_clear": [("a person says it is not clear", plate_state.mark_person_says_not_clear)],
    "take_answer_from_away": [
        ("their answer from their phone that the bed is empty", lambda m: plate_state.take_answer_from_away(
            m, plate_state.question_ref(plate_state.read(m)),
        )),
    ],
    "mark_clear_passed_on": [("their word that it is clear is passed on", plate_state.mark_clear_passed_on)],
}

_ALL_WRITES = [(f"{writer}: {label}", call) for writer, rows in WRITES.items() for label, call in rows]


def test_the_census_finds_every_writer_of_the_plate_store():
    found = _store_writers()
    assert "mark_from_camera" in found and "mark_clear" in found, "the census itself is broken"
    missing = sorted(found - set(WRITES))
    stale = sorted(set(WRITES) - found)
    assert not missing, f"plate_state writes the plate store in {missing}: add each to WRITES, with every way it is called"
    assert not stale, f"WRITES names writers plate_state no longer has: {stale}"


def _violations_after(machine, tmp_path, run: list[tuple[str, object]]) -> list[str]:
    """Hold a recovery, apply *run* in order, and say what grew."""
    name = _recovery(machine, tmp_path)
    before = _startable(machine, name)
    assert before == frozenset(resume_provenance.PERSON_SOURCES & set(_sources())), (
        "the held recovery starts on the person's own yes, and on nothing else"
    )
    found: list[str] = []
    for what, call in run:
        call(machine)
        after = _startable(machine, name)
        found += _only_stops(before, after, what)
        before = after
    return found


@pytest.mark.parametrize("first", [w for w, _ in _ALL_WRITES])
def test_no_write_and_no_run_of_two_starts_a_recovery(machine, tmp_path, monkeypatch, first):
    """Each write alone, then followed by every write, on a fresh held recovery."""
    from tests._kiln_resume import reset_resume_records

    call = dict(_ALL_WRITES)[first]
    problems: list[str] = []
    for index, (second, then) in enumerate(_ALL_WRITES):
        home = tmp_path / f"run-{index}"
        home.mkdir()
        monkeypatch.setenv("KILN_HOME", str(home / "kiln-home"))
        reset_resume_records()
        problems += _violations_after(machine, home, [(first, call), (second, then)])
    assert not problems, "\n".join(sorted(set(problems)))


@pytest.mark.parametrize("answer", [*({"seen": s} for s in plate_state.SEEN_VERDICTS), {"person_says": "bed clear"}])
def test_every_answer_to_the_look_tool_only_stops_it(machine, tmp_path, look_at_plate, answer):
    """The registered tool, as an agent calls it: the picture, then the answer."""
    name = _recovery(machine, tmp_path)
    before = _startable(machine, name)
    look_at_plate()
    look_at_plate(**answer)
    assert not _only_stops(before, _startable(machine, name), f"look_at_plate({answer})")


# ---------------------------------------------------------------------------
# Every door that asks the hold asks it, whatever the record says
# ---------------------------------------------------------------------------

_HOLD = {"start_hold", "start_refusal"}
#: Reads of the record that say whether the plate holds a part.
_PLATE_TESTS = {"occupied", "clear"}


def _called(node: ast.AST) -> set[str]:
    out = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            if isinstance(n.func, ast.Name):
                out.add(n.func.id)
            elif isinstance(n.func, ast.Attribute):
                out.add(n.func.attr)
    return out


def _exits(body: list[ast.stmt]) -> bool:
    return any(isinstance(n, (ast.Return, ast.Continue, ast.Break, ast.Raise)) for stmt in body for n in ast.walk(stmt))


def skips_on_a_plate_test(source: str, functions: set[str] | None = None) -> list[str]:
    """``module.function`` for every function in *source* that asks the hold
    (directly, or through a function of the same module that does) after a
    way out taken on a test of the plate being occupied or clear.  The two
    functions that ARE the hold are not judged."""
    tree = ast.parse(source)
    defs = {n.name: n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    asks = {name for name, node in defs.items() if _called(node) & _HOLD}
    asks |= {name for name, node in defs.items() if _called(node) & asks}
    found = []
    for name in sorted(asks - _HOLD):
        if functions is not None and name not in functions:
            continue
        node = defs[name]
        first_ask = min(
            (n.lineno for n in ast.walk(node) if isinstance(n, ast.Call) and (_called(n) & (_HOLD | asks))),
            default=None,
        )
        for n in ast.walk(node):
            if not isinstance(n, ast.If) or first_ask is None or n.lineno >= first_ask:
                continue
            reads = {a.attr for a in ast.walk(n.test) if isinstance(a, ast.Attribute)}
            if reads & _PLATE_TESTS and _exits(n.body):
                found.append(f"{name} (line {n.lineno})")
    return found


def _kiln_sources() -> dict[str, str]:
    root = Path(kiln.__file__).parent
    return {
        str(path.relative_to(root)): path.read_text(encoding="utf-8")
        for path in sorted(root.rglob("*.py"))
        if "start_hold" in path.read_text(encoding="utf-8") or "start_refusal" in path.read_text(encoding="utf-8")
    }


def test_every_door_that_asks_the_hold_asks_it_on_a_clear_plate():
    sources = _kiln_sources()
    assert "scheduler.py" in sources and "plate_state.py" in sources, "the walk itself is broken"
    found = {rel: hits for rel, text in sources.items() if rel != "plate_state.py" and (hits := skips_on_a_plate_test(text))}
    assert not found, (
        "these doors decide a start before asking the recovery hold when the plate reads clear, so a recovery "
        f"whose part is gone is never held there: {found}.  Ask plate_state.start_hold first."
    )


# ---------------------------------------------------------------------------
# The guard can fail
# ---------------------------------------------------------------------------


def test_the_door_check_finds_a_shortcut_on_a_clear_plate():
    shortcut = (
        "def _pick(self, candidates, state):\n"
        "    if not state.occupied:\n"
        "        return candidates[0]\n"
        "    for job in candidates:\n"
        "        if self._answer(job) is None:\n"
        "            return job\n"
        "def _answer(self, job):\n"
        "    return plate_state.start_hold(self.adapter, file_name=job.file_name)\n"
    )
    assert skips_on_a_plate_test(shortcut) == ["_pick (line 2)"]


def test_the_write_check_finds_a_look_that_starts_a_recovery(machine, tmp_path, monkeypatch):
    """With a recovery's part off the record passed as no hold, a look that
    says the plate is empty is found starting it."""
    monkeypatch.setattr(plate_state, "_resume_kiln_made", lambda adapter, file_name: None)
    problems = _violations_after(machine, tmp_path, dict(WRITES)["mark_from_camera"][:1])
    assert problems and "a look: clear" in problems[0]


def test_the_run_check_finds_a_recovery_put_back_onto_a_new_part(machine, tmp_path, monkeypatch):
    """With nothing dropped when a part leaves the record, a print of the
    same name started since is found taking the old recovery."""
    monkeypatch.setattr(resume_provenance, "drop_recoveries", lambda adapter, jobs: 0)
    clear = ("a person says clear", lambda m: plate_state.mark_clear(m, "human"))
    reprint = ("Kiln starts the same print", lambda m: plate_state.mark_occupied_by_start(m, JOB))
    problems = _violations_after(machine, tmp_path, [clear, reprint])
    assert any("Kiln starts the same print" in p for p in problems), problems
