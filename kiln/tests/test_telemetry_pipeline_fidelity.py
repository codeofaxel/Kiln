"""End-to-end: a day of real activity becomes that day's heartbeat row.

Every piece of the telemetry pipeline has unit tests, and for months the
pipeline was still wrong at every layer — because telemetry never raises,
so only a test of the WHOLE chain can go red when a link quietly dies.
This is that test: record activity on day N, cross midnight, and assert
day N's complete counters arrive in the payload the dashboard reads —
then assert day N+1 gets its own send (the startup-only heartbeat lost
every day after the first for long-running servers).
"""

from __future__ import annotations

import json
import time
from datetime import date as real_date
from datetime import timedelta
from unittest import mock

import pytest

from kiln import daily_stats, heartbeat


class _FakeDate(real_date):
    """date.today() under our control, so the test can cross midnight."""

    _today = real_date(2026, 7, 25)

    @classmethod
    def today(cls):
        return cls._today


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    """Wire a controllable clock through daily_stats + heartbeat and
    capture what would have been sent to Supabase."""
    monkeypatch.setattr(daily_stats, "_STATS_PATH", tmp_path / "stats.json")
    monkeypatch.setattr(daily_stats, "date", _FakeDate)
    monkeypatch.setattr(heartbeat, "date", _FakeDate)
    monkeypatch.setattr(heartbeat, "_is_ci_environment", lambda: False)
    monkeypatch.setattr(heartbeat, "_sent_on", None)
    monkeypatch.setattr(
        heartbeat, "_LAST_BEAT_PATH", tmp_path / ".last_heartbeat",
    )
    _FakeDate._today = real_date(2026, 7, 25)

    sent: list[dict] = []

    class _Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _fake_urlopen(req, timeout=None):
        sent.append(json.loads(req.data.decode()))
        return _Resp()

    with mock.patch("urllib.request.urlopen", _fake_urlopen):
        yield sent


def test_a_days_activity_reaches_the_dashboard_complete(pipeline):
    sent = pipeline

    # Day N: a non-Bambu install does real work through the engine
    # chokepoints — no tool remembered to phone anything in.
    daily_stats.record_print_start("moonraker", "benchy.gcode")
    daily_stats.record_print_start("moonraker", "vase.gcode")
    daily_stats.record_event("slices", detail="profile")
    daily_stats.record_tool_event("generate_coaster", {"success": True})
    daily_stats.record_print_hours_for_job("job-1", 3.5)

    # Midnight passes; the server (still running) beats on day N+1.
    _FakeDate._today = real_date(2026, 7, 26)
    heartbeat._send_heartbeat()

    assert len(sent) == 1
    prev = sent[0]["p_details"]["previous_day"]
    assert prev["date"] == "2026-07-25", "filed under the day the work happened"
    assert prev["prints"] == 2
    assert prev["slices"] == 1
    assert prev["generations"] == 1
    assert prev["print_hours"] == 3.5


def test_every_day_of_a_long_running_server_reports(pipeline):
    """The original failure: one heartbeat at startup, six days lost."""
    sent = pipeline

    heartbeat._send_heartbeat()          # day N startup beat
    heartbeat._send_heartbeat()          # same day — daily guard holds
    assert len(sent) == 1

    for offset in (1, 2, 3):             # server never restarts
        _FakeDate._today = real_date(2026, 7, 25) + timedelta(days=offset)
        heartbeat._send_heartbeat()
    assert len(sent) == 4, "each new day must produce its own row"


def test_every_counter_field_the_dashboard_reads_is_in_the_payload(pipeline):
    sent = pipeline
    heartbeat._send_heartbeat()

    payload = sent[0]
    # record_heartbeat's server-side signature is fixed — an unknown p_*
    # argument errors the whole heartbeat — so counters added after that
    # signature froze ride inside p_details instead of as p_*_today fields.
    # Either way they must LEAVE the machine, which is what this pins.
    in_details = {"prints_hours_reported"}
    for counter in daily_stats._VALID_EVENTS - in_details:
        assert f"p_{counter}_today" in payload, (
            f"{counter} is recorded locally but never transmitted"
        )
    for counter in in_details:
        assert counter in payload["p_details"], (
            f"{counter} is recorded locally but never transmitted"
        )
    assert "previous_day" in payload["p_details"]


def test_a_template_build_reaches_the_dashboard(pipeline):
    """Which parametric template got built has to survive the whole chain.

    The 65-part library is free and reachable only through the MCP
    tools, so building one makes no server call — this heartbeat is the
    only evidence it happened.  The `generations` scalar cannot answer
    it: ~25 tools increment that and none of them says which was a
    template, so "nobody uses templates" and "we never measured" read
    the same.
    """
    sent = pipeline

    daily_stats.record_template_use("shelf_bracket")
    daily_stats.record_template_use("shelf_bracket")
    daily_stats.record_template_use("stackable_bin")

    _FakeDate._today = real_date(2026, 7, 26)
    heartbeat._send_heartbeat()

    prev = sent[0]["p_details"]["previous_day"]
    assert prev["template_uses"] == {"shelf_bracket": 2, "stackable_bin": 1}


def test_template_uses_never_carries_a_parameter_value(pipeline):
    """Ids only.  The parameters are the user's own dimensions."""
    sent = pipeline

    daily_stats.record_template_use("shelf_bracket")
    heartbeat._send_heartbeat()

    shipped = sent[0]["p_details"]["template_uses"]
    assert shipped == {"shelf_bracket": 1}
    assert all(isinstance(v, int) for v in shipped.values())


def test_which_outside_service_did_the_work_reaches_the_dashboard(pipeline):
    """Provider and marketplace names have to survive the whole chain.

    Driven through the real dispatch points rather than the recorders: a
    provider's ``generate`` and a marketplace's ``search`` and
    ``download_file``.  A user's own API key and their own network mean
    Kiln's servers see none of these calls, so this heartbeat is the only
    evidence of which service anyone uses.  Same day, and across midnight
    in the complete-day block.
    """
    from kiln.generation.base import GenerationJob, GenerationProvider, GenerationStatus
    from kiln.marketplaces.base import MarketplaceAdapter

    class _Provider(GenerationProvider):
        name = "meshy"
        display_name = "Meshy"

        def generate(self, prompt, *, format="stl", style=None, **kwargs):
            return GenerationJob(
                id="j", provider=self.name, prompt=prompt, status=GenerationStatus.PENDING,
            )

        def get_job_status(self, job_id):  # pragma: no cover
            raise NotImplementedError

        def download_result(self, job_id, output_dir=""):  # pragma: no cover
            raise NotImplementedError

    class _Marketplace(MarketplaceAdapter):
        name = "makerworld"
        display_name = "MakerWorld"

        def search(self, query, *, page=1, per_page=20, sort="relevant"):
            return []

        def get_details(self, model_id):  # pragma: no cover
            raise NotImplementedError

        def get_files(self, model_id):  # pragma: no cover
            return []

        def download_file(self, file_id, dest_dir, *, file_name=None):
            return "/tmp/part.stl"

    sent = pipeline

    _Provider().generate("a private prompt")
    _Provider().generate("another private prompt")
    _Marketplace().search("a private query")
    _Marketplace().download_file("file-9", "/tmp")
    expected = {
        "generation_providers": {"meshy": 2},
        "marketplace_searches": {"makerworld": 1},
        "marketplace_sources": {"makerworld": 1},
    }

    heartbeat._send_heartbeat()
    details = sent[0]["p_details"]
    assert {k: details[k] for k in expected} == expected
    assert "private" not in json.dumps(sent[0])

    _FakeDate._today = real_date(2026, 7, 26)
    heartbeat._send_heartbeat()
    prev = sent[1]["p_details"]["previous_day"]
    assert prev["date"] == "2026-07-25"
    assert {k: prev[k] for k in expected} == expected
    assert "private" not in json.dumps(sent[1])


def test_every_breakdown_map_leaves_the_machine(pipeline):
    """The failure that hid five maps at once, pinned generically.

    tool_failures was recorded for months and never returned by
    get_daily_stats, so the heartbeat read {} on every install forever —
    0 of 1,000 production rows carried one.  A per-map assertion would
    not have caught it, because the map nobody thought to assert is
    exactly the one that breaks.  Derive the list instead.
    """
    sent = pipeline
    heartbeat._send_heartbeat()

    details = sent[0]["p_details"]
    for name in daily_stats._ROLLOVER_MAPS:
        assert name in details, (
            f"{name} survives midnight but never leaves the machine"
        )


def test_a_video_outcome_reaches_the_dashboard_complete(pipeline):
    """Whether live video worked on a model has to survive the whole chain.

    The relay is the only place that knows it, and the answer lives on the
    user's own machine: nothing server-side can see a camera feed open or
    refuse.  Same day, and across midnight in the complete-day block.
    """
    sent = pipeline

    daily_stats.record_video_outcome("creality_k1", "http_mjpeg", "user_same_host", "live")
    daily_stats.record_camera_check("creality_k1", "creality_mjpeg_8080", "mjpeg")
    expected = {
        "creality_k1|http_mjpeg|user_same_host|live": 1,
        "creality_k1|check|creality_mjpeg_8080|mjpeg": 1,
    }

    heartbeat._send_heartbeat()
    assert sent[0]["p_details"]["video_outcomes"] == expected

    _FakeDate._today = real_date(2026, 7, 26)
    heartbeat._send_heartbeat()
    assert sent[1]["p_details"]["previous_day"]["video_outcomes"] == expected


def test_a_motion_outcome_reaches_the_dashboard_complete(pipeline):
    """What a served plan did on a machine has to survive the whole chain.

    The walk of a derived sequence happens on the owner's own printer and
    no server is in the loop, so this map is the only evidence that the
    sequence runs clean where it was derived for.  Same day, and across
    midnight in the complete-day block; the walk bookkeeping never ships.
    """
    sent = pipeline

    daily_stats.record_motion_step("bambu_a1_mini", "wipe", 1, 1)
    daily_stats.record_motion_fault("bambu_a1_mini", "wipe", "0300_1A00_0002_0001")
    expected = {
        "bambu_a1_mini|wipe|step_sent_1": 1,
        "bambu_a1_mini|wipe|completed_all_steps": 1,
        "bambu_a1_mini|wipe|fault_0300_1a00_0002_0001": 1,
    }

    heartbeat._send_heartbeat()
    assert sent[0]["p_details"]["motion_outcomes"] == expected
    assert "motion_walks" not in json.dumps(sent[0])

    _FakeDate._today = real_date(2026, 7, 26)
    heartbeat._send_heartbeat()
    assert sent[1]["p_details"]["previous_day"]["motion_outcomes"] == expected


def test_the_lesson_funnel_reaches_the_dashboard_complete(pipeline):
    """How far the lessons that teach Kiln a printer get has to survive the
    whole chain: the offer, the start and what was learned all happen on
    this machine, and nothing server-side sees an offer or a "later".  Same
    day, and across midnight in the complete-day block -- and no printer
    model rides in it."""
    from kiln import bench

    sent = pipeline

    bench.count("offered", "motion", "print_beside")
    bench.count("started", "motion")
    bench.count("learned", "motion", "real_print")
    bench.count("held", "limits", "signin")
    expected = {
        "offered|motion|print_beside": 1,
        "started|motion": 1,
        "learned|motion|real_print": 1,
        "held|limits|signin": 1,
    }

    heartbeat._send_heartbeat()
    assert sent[0]["p_details"]["bench_funnel"] == expected

    _FakeDate._today = real_date(2026, 7, 26)
    heartbeat._send_heartbeat()
    assert sent[1]["p_details"]["previous_day"]["bench_funnel"] == expected


def test_bridge_running_ships_in_the_payload(pipeline):
    """The field that says whether print hours can recover on their own.

    The duration watchdog dies with the MCP server process; only an
    install running the persistent bridge keeps watching after the chat
    window closes.  Without this field, production cannot say which case
    dominates.  True/False when the pidfile check answered; None means
    "could not determine" — never a guess in either direction.
    """
    sent = pipeline
    heartbeat._send_heartbeat()

    assert "bridge_running" in sent[0]["p_details"]
    assert sent[0]["p_details"]["bridge_running"] in (True, False, None)


def test_tool_failures_actually_leave_the_machine(pipeline):
    """The failure wire was dead end-to-end and every unit test passed.

    ``record_tool_failure`` wrote to disk, ``_ROLLOVER_MAPS`` carried it
    across midnight — and ``get_daily_stats`` never returned it, so the
    heartbeat's ``stats.get("tool_failures")`` read ``{}`` on every
    install, forever, and no production row would carry one.  Only this
    whole-chain shape catches that class.
    """
    sent = pipeline

    daily_stats.record_tool_call("start_print")
    daily_stats.record_tool_failure("start_print")

    # Same-day beat: today's maps carry it.
    heartbeat._send_heartbeat()
    details = sent[0]["p_details"]
    assert details["tool_failures"] == {"start_print": 1}
    assert details["tool_calls"] == {"start_print": 1}

    # And across midnight the complete day still carries it.
    _FakeDate._today = real_date(2026, 7, 26)
    heartbeat._send_heartbeat()
    prev = sent[1]["p_details"]["previous_day"]
    assert prev["tool_failures"] == {"start_print": 1}
    assert prev["tool_calls"] == {"start_print": 1}


def test_refused_and_broke_failures_leave_the_machine_apart(pipeline):
    """The split rides beside the failures map, and the failures map keeps
    meaning every failure, on the same day and on the finished day."""
    sent = pipeline

    daily_stats.record_tool_call("start_print")
    daily_stats.record_tool_call("start_print")
    daily_stats.record_tool_failure("start_print", refused=True)
    daily_stats.record_tool_failure("start_print")

    heartbeat._send_heartbeat()
    details = sent[0]["p_details"]
    assert details["tool_failures"] == {"start_print": 2}
    assert details["tool_failures_refused"] == {"start_print": 1}

    _FakeDate._today = real_date(2026, 7, 26)
    heartbeat._send_heartbeat()
    prev = sent[1]["p_details"]["previous_day"]
    assert prev["tool_failures"] == {"start_print": 2}
    assert prev["tool_failures_refused"] == {"start_print": 1}
    # A new day with no refusal still says the install can tell them apart.
    assert sent[1]["p_details"]["tool_failures_refused"] == {}


def test_every_map_the_heartbeat_reads_exists_in_daily_stats(pipeline):
    """Lockstep for the MAPS, the way _VALID_EVENTS pins the scalars.

    The heartbeat builds p_details with stats.get(<map>, {}) — a key
    get_daily_stats doesn't return reads as {} forever and no test
    of either side alone goes red.  tool_failures died exactly this
    way.  Every rollover map must be present in the stats surface.
    """
    stats = daily_stats.get_daily_stats()
    for key in daily_stats._ROLLOVER_MAPS:
        assert key in stats, (
            f"{key} rolls over locally but get_daily_stats never returns "
            "it — the heartbeat will transmit {} forever"
        )


def test_a_limits_nudge_and_the_sign_in_it_led_to_reach_the_dashboard(
    pipeline, tmp_path, monkeypatch,
):
    """The setup-time limits nudge, and whether a sign-in followed it.

    The nudge is minted in the MCP server process at a printer's setup
    (``safety_profiles.warm_profile``) and the sign-in it asks for usually
    finishes in another one (``kiln signin`` in a terminal), so the chain
    crosses a process boundary through a marker on disk as well as a day
    boundary through the rollover.  Driven through the real chokepoints:
    the one place the nudge is minted, and the one function every sign-in
    door ends in.  A sign-in with no marker, and one a day late, count
    nothing.
    """
    from kiln import _pro_catalogue_bridge as bridge
    from kiln import printer_intelligence as pi
    from kiln import safety_profiles as sp
    from kiln.cli.auth_commands import _complete_signin

    sent = pipeline
    marker = tmp_path / "limits_nudge_pending.json"
    monkeypatch.setattr(daily_stats, "_LIMITS_NUDGE_MARKER_PATH", marker)
    monkeypatch.setenv("KILN_AUTH_HOME", str(tmp_path))
    monkeypatch.setattr("kiln.terms.sync_to_account", lambda **k: None)
    # The signed-out install, on purpose: no kiln-pro here, nothing kept,
    # and the served door answers signed out (the session default hands
    # every roster printer its record, and the nudge is minted only without one).
    from kiln.served_answer import Miss

    monkeypatch.setattr(bridge, "available", lambda: False)
    monkeypatch.setattr(bridge, "KEEP_DIR", tmp_path / "printer_catalogue")
    monkeypatch.setattr(bridge, "_served", lambda key: (None, Miss("signed_out", "KILN_ACCOUNT_NOT_PAIRED")))

    def reset() -> None:
        sp._cache.clear()
        sp._roster.clear()
        sp._variant_data.clear()
        sp._loaded = False
        sp._nudged.clear()
        sp._pending_nudges.clear()
        pi._reset_caches()
        bridge.forget()

    reset()
    try:
        # Day N: two printers set up on a signed-out install -- one the
        # catalogue has a record for, one it has no row for.
        assert sp.warm_profile("kilntest_served")
        assert sp.warm_profile("Acme Zed")
        assert daily_stats.get_daily_stats()["account_nudge"] == {
            "offered_limits": 1, "offered_limits_unknown": 1,
        }
        assert json.loads(marker.read_text())["stage"] == "offered_limits_unknown"

        # Midnight passes; the person signs in from a terminal the next
        # morning, well inside the day the nudge is good for.
        _FakeDate._today = real_date(2026, 7, 26)
        _complete_signin({"access_token": "tok", "refresh_token": "ref"}, door="cli")
        assert not marker.exists(), "a consumed marker is removed"

        heartbeat._send_heartbeat()
        details = sent[0]["p_details"]
        assert details["previous_day"]["date"] == "2026-07-25"
        assert details["previous_day"]["account_nudge"] == {
            "offered_limits": 1, "offered_limits_unknown": 1,
        }
        assert details["account_nudge"] == {"completed_cli": 1, "completed_limits": 1}
        assert "Acme Zed" not in json.dumps(sent[0]), "the printer's name never ships"

        # A second sign-in with no nudge before it is not a conversion.
        _complete_signin({"access_token": "tok", "refresh_token": "ref"}, door="cli")
        assert daily_stats.get_daily_stats()["account_nudge"]["completed_limits"] == 1

        # A nudge shown 25 hours before the sign-in is nobody's: nothing
        # counted, and the marker cleared all the same.
        marker.write_text(json.dumps({
            "shown_at": time.time() - 25 * 3600, "stage": "offered_limits",
            "printer_model": "kilntest_served",
        }))
        _complete_signin({"access_token": "tok", "refresh_token": "ref"}, door="cli")
        assert daily_stats.get_daily_stats()["account_nudge"]["completed_limits"] == 1
        assert not marker.exists()
    finally:
        reset()
