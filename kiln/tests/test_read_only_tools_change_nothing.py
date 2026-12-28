"""A tool marked read-only reaches nothing that changes the person's things.

``test_every_tool_is_annotated.py`` proves each tool CARRIES a label; this
proves a read-only label is TRUE.  A host runs a read-only tool without
asking, so one that reaches a printer command, a saved-record write, a spent
allowance, a stored secret, an event Kiln acts on, a place the caller names,
or another tool that changes things runs that change unasked.  The walk and
its rules live in ``tests/_read_only_reach.py``, shared with kiln-pro's twin
so both repos judge alike.

A finding is fixed by relabelling the tool (or moving the change out of it),
never by widening the rules.  ``DECIDED`` is for a hit that really changes
nothing the person owns, with the reason.  A key is ``"<name>: <what>"``,
where ``<name>`` is the tool or any function on the hit's chain (its full
``module.function`` name where two share a short one), so deciding a writer
once covers every tool that reaches it.  A key no hit matches is stale
and fails, so the list cannot outlive what it excuses.

``KNOWN_GAPS`` is the other list: a write a named read-only tool really makes
and should not.  Each names its tools and a day; it is said on every run, and
fails past its day.
"""

from __future__ import annotations

import threading
import warnings
from datetime import date

import kiln.server as server
from kiln.events import Event, EventBus, EventType
from tests import _read_only_reach as scan

#: "<tool or function on the chain>: <what>" -> why it changes nothing the
#: person owns.  Public Kiln's writers are decided beside the rules
#: (``_read_only_reach.DECIDED``) so kiln-pro's twin reads the same decision.
DECIDED: dict[str, str] = scan.DECIDED


def _decided_by(hit: scan.Reach) -> str | None:
    return scan.decided_by(hit, DECIDED)


def _findings() -> list[scan.Reach]:
    server._ensure_internal_tool_plugins_registered()
    registry = dict(server.mcp._tool_manager._tools)
    read_only, changing = scan.read_only_tools(registry)
    found: list[scan.Reach] = []
    for name, fn in sorted(read_only.items()):
        if (getattr(fn, "__module__", "") or "").startswith("kiln_pro"):
            continue  # kiln-pro's own tests judge kiln-pro's tools
        # Public code only, as every plain install and public CI has it; what
        # kiln-pro adds to a public tool is judged by kiln-pro's twin.
        found.extend(scan.reach(name, fn, changing, public_only=True))
    return found


def test_no_read_only_tool_reaches_a_change() -> None:
    found = _findings()
    open_hits = [hit for hit in found if _decided_by(hit) is None]
    gaps = sorted({f"{hit.tool}: {scan.KNOWN_GAPS[key].why} (by {scan.KNOWN_GAPS[key].by})"
                   for hit in open_hits if (key := scan.gap_of(hit))})
    if gaps:
        warnings.warn("read-only tools with a known gap:\n  " + "\n  ".join(gaps), stacklevel=1)
    undecided = sorted({str(hit) for hit in open_hits if scan.gap_of(hit) is None})
    assert not undecided, (
        "read-only tools that reach a change (relabel them, or move the change out):\n  "
        + "\n  ".join(undecided)
    )
    unmatched = sorted(set(DECIDED) - {_decided_by(hit) for hit in found})
    # A row no tool's walk matched is stale only when the writer it names no
    # longer writes that way.  Whether a tool's walk REACHES a writer in a
    # given process is not stable: the walk resolves a function's globals
    # and function-level imports from the live process, and a full run's
    # workers can read ``kiln.usage_ledger.record_refusal`` as unreached
    # while a fresh process finds it.  Walking the named writer itself is
    # stable.
    stale = [key for key in unmatched if not _still_writes(key)]
    assert not stale, f"DECIDED rows whose writer no longer writes that way: {stale}"


def _still_writes(key: str) -> bool:
    """Whether the ``module.function`` a DECIDED key names still reaches the
    write the key describes, walked from that function itself."""
    import importlib

    name, _, what = key.partition(": ")
    module_name, _, attr = name.rpartition(".")
    if not module_name.startswith("kiln"):
        return False
    try:
        fn = getattr(importlib.import_module(module_name), attr)
    except Exception:  # noqa: BLE001 -- a writer that is gone is a stale row
        return False
    _read_only, changing = scan.read_only_tools(dict(server.mcp._tool_manager._tools))
    return any(hit.what == what for hit in scan.reach(attr, fn, changing, public_only=True))


def test_every_known_gap_is_still_real_and_not_past_its_day() -> None:
    server._ensure_internal_tool_plugins_registered()
    read_only, _changing = scan.read_only_tools(dict(server.mcp._tool_manager._tools))
    for key, gap in scan.KNOWN_GAPS.items():
        assert gap.tools <= set(read_only), f"{key} names a tool that is gone or no longer read-only"
        assert _still_writes(key), f"{key} no longer writes that way: remove it"
        assert date.today() <= date.fromisoformat(gap.by), f"past its day: {key}: {gap.why}"


def test_a_known_gap_covers_only_the_tools_it_names() -> None:
    writer, what = "kiln.fake.keeps_a_note", "store write _write_store"
    key = f"{writer}: {what}"
    gaps = {key: scan.Gap(tools=frozenset({"a_named_tool"}), by="2000-01-01", why="a write to be moved")}
    named = scan.Reach("a_named_tool", what, "tool -> helper", (writer,))
    another = scan.Reach("some_other_tool", what, "tool -> helper", (writer,))
    assert scan.gap_of(named, gaps) == key
    assert scan.gap_of(another, gaps) is None and _decided_by(another) is None
    assert scan.gap_of(named) is None, "a gap is one the list names, and no other"


def test_the_daily_report_is_cleared_and_nothing_else_in_its_module_is() -> None:
    """A read that sets off the daily status report is cleared by the report's
    own rows, whichever tool it is; the same record written from anywhere else,
    or another write beside the report, is still a finding."""
    from kiln import printer_self_report as report

    def _write_store(data: dict) -> None: ...

    def reads_a_printer() -> dict:
        report.send_for(None)
        return {}

    def writes_the_record_itself() -> dict:
        from kiln.printer_self_report import _write_record

        _write_record(frozenset(), {})
        return {}

    def reads_and_writes() -> dict:
        report.send_for(None)
        _write_store({})
        return {}

    _kiln(_write_store, reads_a_printer, writes_the_record_itself, reads_and_writes)

    def undecided(tool) -> set[str]:
        hits = scan.reach(tool.__name__, tool, {}, public_only=True)
        return {hit.what for hit in hits if _decided_by(hit) is None and scan.gap_of(hit) is None}

    # The rows are doing the clearing: the walk does reach both.
    assert {"store write _write_record", "printer command status_report"} <= set(_whats(reads_a_printer))
    assert undecided(reads_a_printer) == set()
    assert undecided(writes_the_record_itself) == {"store write _write_record"}
    assert undecided(reads_and_writes) == {"store write _write_store"}


def test_a_decision_whose_function_is_gone_is_stale() -> None:
    assert _still_writes("kiln.printer_self_report.send_for: store write _write_record")
    assert not _still_writes("kiln.printer_self_report.no_such_function: store write _write_record")
    assert not _still_writes("kiln.printer_self_report.send_for: store write _no_such_write")


def test_asking_which_version_a_file_is_keeps_no_record_of_the_file(tmp_path, monkeypatch) -> None:
    from kiln import print_lineage
    from kiln.auto_record_hook import saved_version_of_print_file

    kept: list[str] = []
    monkeypatch.setattr(print_lineage, "_keep_foreign", lambda path, *_a, **_k: kept.append(path) or {})
    sliced = tmp_path / "from_somewhere_else.gcode"
    sliced.write_text("G28\nG1 X10 Y10 E1\n")
    print_lineage.resolve(sliced.name, local_paths=[str(sliced)])
    assert kept == [str(sliced)]  # the record a print's own start keeps
    kept.clear()
    assert saved_version_of_print_file(str(sliced)) == {}
    assert kept == []


def test_a_copy_made_inside_a_read_only_tools_call_is_known_to_that_call_alone(tmp_path, monkeypatch) -> None:
    """A read-only tool that makes a copy of a part on its way to an answer
    keeps no line of which file the copy came from.  Inside the call the copy
    still reads as the part it was made from; a tool that is not read-only
    keeps the line, as content hashes.  Each call goes through the step every
    tool call passes, with the tool's own label."""
    import asyncio
    import os
    from types import SimpleNamespace

    from kiln import made_from, print_lineage, print_signoff
    from kiln.held_versions import file_sha256
    from kiln.tool_annotations import creates, read_only

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    part = tmp_path / "part.stl"
    part.write_text("solid part\nendsolid part\n")
    read_as: dict[str, str] = {}

    async def here(name: str, _given: dict, **_kw) -> dict:
        copy = tmp_path / f"{name}.stl"
        copy.write_text(f"solid {name}\nendsolid {name}\n")
        print_signoff.note_copy(str(part), str(copy), how=print_signoff.COPY_MOVED)
        read_as[name] = print_signoff.approved_part(str(copy))
        return {"ok": True}

    tools = {
        "looks": SimpleNamespace(annotations=read_only("Looks")),
        "makes": SimpleNamespace(annotations=creates("Makes")),
    }
    for name in tools:
        asyncio.run(server._served_or_here(SimpleNamespace(_tools=tools), here, name, {}, None, False))
    print_lineage.flush()
    assert read_as == {"looks": os.path.realpath(part), "makes": os.path.realpath(part)}
    assert made_from.parents(file_sha256(tmp_path / "looks.stl")) is None
    assert made_from.parents(file_sha256(tmp_path / "makes.stl")) == {
        "from": [file_sha256(part)], "same": True, "tool": print_signoff.COPY_MOVED,
    }


def test_the_server_says_which_call_is_of_a_read_only_tool() -> None:
    """The step every tool call passes tells a read-only tool's call from one
    that changes things, by the tool's own label, for the whole call."""
    import asyncio
    from types import SimpleNamespace

    from kiln import made_from
    from kiln.tool_annotations import creates, destructive, read_only

    tools = {
        "looks": SimpleNamespace(annotations=read_only("Looks")),
        "makes": SimpleNamespace(annotations=creates("Makes")),
        "spends": SimpleNamespace(annotations=destructive("Spends")),
        "says_nothing": SimpleNamespace(annotations=None),
    }
    seen: dict[str, bool] = {}

    async def here(name: str, _given: dict, **_kw) -> dict:
        seen[name] = made_from._only_reads.get()
        return {"ok": True}

    for name in (*tools, "not_registered"):
        asyncio.run(server._served_or_here(SimpleNamespace(_tools=tools), here, name, {}, None, False))
    assert seen == {"looks": True, "makes": False, "spends": False, "says_nothing": False, "not_registered": False}
    assert made_from._only_reads.get() is False
    server._ensure_internal_tool_plugins_registered()
    registered = server.mcp._tool_manager._tools
    assert all(server._marked_read_only(registered[name]) for name in ("estimate_print_time", "slice_and_estimate", "preflight_check"))
    assert not server._marked_read_only(registered["slice_model"])


def test_choosing_a_printer_gives_no_saved_version_its_id(tmp_path, monkeypatch) -> None:
    """A saved version whose file names no id gets one when its design's
    saved versions are recorded in the design's history.  The lookup a door
    that only reads asks records nothing, and names no version until one
    has its id; the lookup a door that slices or prints asks still gives it."""
    import hashlib
    import json

    import kiln.design_versions as design_versions
    import kiln.history_vault as history_vault
    from kiln import held_versions
    from kiln.auto_record_hook import version_of_print_file, version_on_record_of_print_file

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    monkeypatch.setattr(history_vault, "_kiln_home", lambda: tmp_path / ".kiln")
    monkeypatch.setattr(design_versions, "_DEFAULT_DB_PATH", str(tmp_path / ".kiln" / "design_versions.db"))
    folder = tmp_path / ".kiln" / "designs" / "mug"
    folder.mkdir(parents=True)
    model = tmp_path / "mug.stl"
    model.write_bytes(b"solid mug\nendsolid mug\n")
    kept = folder / f"mesh.{hashlib.sha256(model.read_bytes()).hexdigest()[:16]}.stl"
    kept.write_bytes(model.read_bytes())
    recipe = {"name": "Mug", "version": 1, "design_id": "mug", "stl_path": str(kept),
              "created": "2026-12-01T10:00:00+00:00"}
    for name in (".kiln_recipe.v1.json", ".kiln_recipe.json"):
        (folder / name).write_text(json.dumps(recipe), encoding="utf-8")

    def in_history() -> set[str]:
        vault = history_vault.HistoryVault()
        try:
            return vault.version_ids("mug")
        finally:
            vault.close()

    recorded: list[str] = []
    record = held_versions._settle
    monkeypatch.setattr(held_versions, "_settle", lambda design_id: recorded.append(design_id) or record(design_id))

    assert version_on_record_of_print_file(str(model)) is None
    assert recorded == [] and in_history() == set()
    given = version_of_print_file(str(model))
    assert given and recorded == ["mug"]
    assert in_history() == {given}
    assert version_on_record_of_print_file(str(model)) == given
    assert recorded == ["mug"]


def test_asking_which_way_up_a_part_stands_without_turning_it_writes_nothing(tmp_path, monkeypatch) -> None:
    """``show_on_stage`` asks with ``may_turn`` off: whatever the answer, no
    note is written, no copy is made and the file is not rewritten."""
    from kiln import _pro_arrival_pose_bridge as bridge
    from kiln import arrival, arrival_pose
    from kiln.served_answer import Miss

    written: list[str] = []
    monkeypatch.setattr(arrival, "_write", lambda note, body: written.append(note))
    monkeypatch.setattr(arrival_pose, "turn_file", lambda path, turn: written.append(path))
    monkeypatch.setattr(arrival_pose, "measure_file", lambda path: {"poses": []})
    part = tmp_path / "part.stl"
    part.write_text("solid part\nendsolid part\n")
    stands = bridge.Verdict("keep", "+Z", None, "It stands as it arrived.")
    answers = [
        (bridge.Verdict("turn", "+Y", {"x": 90.0, "y": 0.0, "z": 0.0}, "It arrived on its back."), None),
        (stands, None),
        (bridge.Verdict("unsure", None, None, "Kiln could not tell which way up it goes."), None),
        (None, Miss("offline")),
    ]
    monkeypatch.setattr(bridge, "judge", lambda facts: (stands, None))
    arrival_pose.stand_up(str(part))
    assert written == [str(part) + arrival.NOTE_SUFFIX]  # the note a door that may turn the file keeps
    written.clear()
    for answer in answers:
        monkeypatch.setattr(bridge, "judge", lambda facts, answer=answer: answer)
        arrival_pose.stand_up(str(part), may_turn=False)
    assert written == []
    assert [found.name for found in tmp_path.iterdir()] == ["part.stl"]


# --- Each rule can fail ------------------------------------------------------


def _kiln(*fns):
    for fn in fns:
        fn.__module__ = "kiln.fake"
    return fns[-1]


def _whats(tool) -> list[str]:
    return [hit.what for hit in scan.reach(tool.__name__, tool, {})]


def test_the_walk_sees_a_printer_command_two_calls_down() -> None:
    """A helper that starts a print is found through a helper."""

    class _Adapter:
        def start_print(self, path: str) -> None: ...

    adapter = _Adapter()

    def _go(path: str) -> None:
        adapter.start_print(path)

    def _middle(path: str) -> None:
        _go(path)

    def looks_harmless(path: str) -> dict:
        _middle(path)
        return {}

    _kiln(_go, _middle, looks_harmless)
    assert "printer command start_print" in _whats(looks_harmless)


def test_reads_of_a_printer_stay_read_only() -> None:
    commands = scan.printer_commands()
    for read in ("get_state", "get_job", "get_snapshot", "list_files", "async_get_state"):
        assert read not in commands
    for command in ("start_print", "cancel_print", "send_gcode", "set_tool_temp", "home_axes"):
        assert command in commands


def test_commands_only_some_brands_have_are_commands() -> None:
    """``set_light`` exists on the Bambu adapter alone, ``skip_objects`` on
    five; the base class names neither."""
    commands = scan.printer_commands()
    for command in ("set_light", "set_fan", "skip_objects", "set_speed_profile"):
        assert command in commands, command


def test_an_allowance_spent_behind_a_leading_underscore_is_seen() -> None:
    def _consume_return(machine: str) -> bool:
        return True

    def status(machine: str) -> dict:
        _consume_return(machine)
        return {}

    _kiln(_consume_return, status)
    assert "spends an allowance (_consume_return)" in _whats(status)


def test_a_plain_store_writer_call_is_seen() -> None:
    def _write_store(data: dict) -> None: ...

    def status() -> dict:
        _write_store({"engaged": "garage"})
        return {}

    _kiln(_write_store, status)
    assert "store write _write_store" in _whats(status)


def test_a_branch_for_another_tools_name_is_not_this_tools() -> None:
    """One stub serves every served tool, made with each tool's own name,
    and a recorded nozzle swap marks the printer repaired on that one name.
    Judged as one body, the swap's write would be charged to every read-only
    stub.  The stub made for the recording name still reaches the
    write; the same stub made for a read does not; and a test the walk
    cannot decide keeps both branches."""

    def _write_store(data: dict) -> None: ...

    def _make(_name: str):
        def stub() -> dict:
            if _name == "record_swap":
                _write_store({"repaired": True})
            if _name in ("record_swap", "record_other"):
                _write_store({"forgot": True})
            return {}

        return stub

    def undecided(name: str) -> dict:
        if name == "record_swap":
            _write_store({"repaired": True})
        return {}

    reader, recorder = _make("look"), _make("record_swap")
    _kiln(_write_store, reader, recorder, undecided)
    assert _whats(recorder) == ["store write _write_store", "store write _write_store"]
    assert _whats(reader) == []
    assert "store write _write_store" in _whats(undecided)


def test_a_bare_write_and_a_marker_write_are_seen() -> None:
    """The consent-window store writes through ``_write`` and the cool-down
    note through ``_write_marker``; both must be seen."""

    def _write(windows: list) -> None: ...

    def _write_marker(data: dict) -> None: ...

    def status() -> dict:
        _write([])
        _write_marker({})
        return {}

    _kiln(_write, _write_marker, status)
    assert {"store write _write", "store write _write_marker"} <= set(_whats(status))


def test_a_submodule_imported_from_its_package_is_seen_whatever_ran_first(tmp_path, monkeypatch) -> None:
    """``from kiln import consent_windows`` binds a submodule that is an
    attribute of ``kiln`` only once something imported it.  A walk that reads
    the attribute alone cannot see into the module and calls two status tools
    clean, then finds their writes once another test has imported it.  So
    the walk imports the submodule the way Python does."""
    import importlib
    import sys

    pkg = tmp_path / "zz_walk_pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "sub.py").write_text("def f():\n    return 1\n")
    (tmp_path / "zz_walk_user.py").write_text(
        "def g():\n    from zz_walk_pkg import sub\n    return sub.f()\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        user = importlib.import_module("zz_walk_user")
        assert "zz_walk_pkg.sub" not in sys.modules
        names = scan._scope(user.g, scan._tree(user.g))
        assert getattr(names.get("sub"), "__name__", None) == "zz_walk_pkg.sub"
    finally:
        for name in ("zz_walk_user", "zz_walk_pkg.sub", "zz_walk_pkg"):
            sys.modules.pop(name, None)


class _Engine:
    def judge(self, readings: dict) -> None:
        self._announce(readings)

    def _announce(self, readings: dict) -> None:
        _bus.publish(Event(type=EventType.PRINT_FAILED, data=readings))


_Engine.__module__ = _Engine.judge.__module__ = _Engine._announce.__module__ = "kiln.fake"
_bus = EventBus()


def _get_engine() -> _Engine:
    return _Engine()


def test_a_method_on_an_object_and_on_self_is_followed_to_an_event() -> None:
    """The incident shape: tool -> getter's typed object -> method -> self
    method -> a print-failed announcement, which retires a watchdog."""

    def detect(readings: dict) -> dict:
        engine = _get_engine()
        engine.judge(readings)
        return {}

    _kiln(_get_engine, detect)
    assert any("announces PRINT_FAILED" in what for what in _whats(detect))


def test_only_an_event_kiln_acts_on_is_a_change() -> None:
    """Print-failed retires a watchdog; an event only the wildcard listeners
    hear is saved and sent to webhooks, which tells and changes nothing; an
    event whose type the walk cannot read counts as acted on."""
    import ast

    notice = next(k.name for k in EventType if k.name not in scan.acted_on_events())

    def announces(source: str) -> list[str]:
        return [w for w in scan._effects(ast.parse(source), frozenset()) if "announces" in w]

    assert announces("bus.publish(Event(type=EventType.PRINT_FAILED))")
    assert not announces(f"bus.publish(Event(type=EventType.{notice}))")
    assert announces("bus.publish(event)")


def test_a_function_handed_to_a_thread_is_followed() -> None:
    def _cool_down() -> None:
        _write_store({"hotend": 0})

    def _write_store(data: dict) -> None: ...

    def status() -> dict:
        threading.Thread(target=_cool_down).start()
        return {}

    _kiln(_cool_down, _write_store, status)
    assert "store write _write_store" in _whats(status)


def test_a_place_the_caller_names_is_a_write() -> None:
    def preview(texture: str, output_path: str = "") -> dict:
        return {}

    _kiln(preview)
    assert "writes where the caller says (output_path)" in _whats(preview)


def test_the_walk_goes_past_four_calls() -> None:
    def _write_store(data: dict) -> None: ...

    def _f5() -> None:
        _write_store({})

    def _f4() -> None:
        _f5()

    def _f3() -> None:
        _f4()

    def _f2() -> None:
        _f3()

    def _f1() -> None:
        _f2()

    def status() -> dict:
        _f1()
        return {}

    _kiln(_write_store, _f5, _f4, _f3, _f2, _f1, status)
    assert "store write _write_store" in _whats(status)


def _paid(*fns):
    for fn in fns:
        fn.__module__ = "kiln_pro"
    return fns[-1]


def test_the_public_check_never_walks_into_paid_code() -> None:
    """Public code that calls into kiln-pro is judged where kiln-pro is: on a
    machine with it installed the full walk sees the write, the public walk
    never does (exactly what public CI, with no kiln-pro, sees), and
    ``added_by_pro`` hands that one finding to kiln-pro's twin."""

    def _write_store(data: dict) -> None: ...

    def _paid_helper() -> None:
        _write_store({"x": 1})

    def status() -> dict:
        _paid_helper()
        return {}

    _paid(_write_store, _paid_helper)
    _kiln(status)
    full = [hit.what for hit in scan.reach("status", status, {})]
    assert "store write _write_store" in full
    assert scan.reach("status", status, {}, public_only=True) == []
    assert [hit.what for hit in scan.added_by_pro("status", status, {})] == ["store write _write_store"]


def test_a_public_write_reached_through_paid_code_stays_the_public_checks() -> None:
    """A public writer met first through kiln-pro is still walked as public,
    so the public check judges it and the twin is handed only the paid path."""

    def _write_store(data: dict) -> None: ...

    def _public_writer() -> None:
        _write_store({"x": 1})

    def _paid_helper() -> None:
        _public_writer()

    def status() -> dict:
        _paid_helper()
        _public_writer()
        return {}

    _kiln(_write_store, _public_writer, status)
    _paid(_paid_helper)
    public = scan.reach("status", status, {}, public_only=True)
    assert [hit.via for hit in public] == ["status -> _public_writer"]
    paid = scan.added_by_pro("status", status, {})
    assert [hit.via for hit in paid] == ["status -> _paid_helper -> _public_writer"]


def test_an_event_only_paid_code_acts_on_is_not_a_public_finding(monkeypatch) -> None:
    from types import SimpleNamespace

    def _public_handler(event) -> None: ...

    def _paid_handler(event) -> None: ...

    _kiln(_public_handler)
    _paid(_paid_handler)
    bus = SimpleNamespace(_handlers={
        EventType.PRINT_FAILED: [(_public_handler, None)],
        EventType.PRINT_PAUSED: [(_paid_handler, None)],
    })
    monkeypatch.setattr(server, "_get_event_bus", lambda: bus)
    scan.acted_on_events.cache_clear()
    try:
        assert scan.acted_on_events(True) == {"PRINT_FAILED"}
        assert scan.acted_on_events(False) == {"PRINT_FAILED", "PRINT_PAUSED"}
    finally:
        scan.acted_on_events.cache_clear()


# --- defects found by review; each fails without its fix -------------------


def test_a_read_that_follows_a_rename_reaches_no_write_once_the_queue_exists() -> None:
    """The 1.5.1 lap: public CI went red on two of three Pythons and green on
    the third with the same tree.  The walk resolves a module global from the
    function's live globals, so ``_queue`` read as ``None`` in a worker where
    no earlier test had built the queue (nothing reached) and as a
    ``PrintQueue`` in one where a test had (its ``rename_printer`` body held a
    SQL UPDATE, charged to every read-only tool that resolves a printer).
    The follow now lives in ``PrintQueue.follow_rename``, a body with no
    write, so the answer no longer depends on which test ran first.  This
    builds the queue before walking, the posture that went red."""
    server._get_queue()
    assert server._queue is not None
    fn = server.mcp._tool_manager._tools["ams_status"].fn
    read_only, changing = scan.read_only_tools(dict(server.mcp._tool_manager._tools))
    assert "ams_status" in read_only
    hits = scan.reach("ams_status", fn, changing, public_only=True)
    undecided = sorted(str(h) for h in hits if _decided_by(h) is None)
    assert not undecided, undecided


def test_a_branch_on_a_modules_own_tool_table_is_decided_by_the_stubs_name() -> None:
    """One stub serves every served tool, and its delete branch asks whether
    the stub's own name is in ``served_delete.TOOLS``.  A read-only stub is
    not in that table, so it never takes the branch and is not charged with
    the delete; a stub that is in it stays undecided, both branches kept."""
    import ast

    from kiln import served_delete

    test = ast.parse("_name in served_delete.TOOLS and not kwargs.pop(flag, False)", mode="eval").body
    assert scan._settled(test, {"_name": "analyze_printability"}) is False
    assert scan._settled(test, {"_name": next(iter(served_delete.TOOLS))}) is None
    plain = ast.parse("_name in served_delete.TOOLS", mode="eval").body
    assert scan._settled(plain, {"_name": next(iter(served_delete.TOOLS))}) is True
    # A table the walk cannot read keeps both branches.
    unknown = ast.parse("_name in nowhere.TOOLS", mode="eval").body
    assert scan._settled(unknown, {"_name": "analyze_printability"}) is None
