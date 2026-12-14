"""The turn-it-over link for a locally installed Kiln.

Without it Kiln's 3D stage is reachable only through the hosted connection,
and a local install — how nearly every user runs it — ends a design at a
flat PNG with the mesh sitting right there on disk.
"""

from __future__ import annotations

import struct
import time

import pytest

from kiln import stage_link


def _stl(path, triangles: int = 2):
    data = bytearray(b"\x00" * 80) + struct.pack("<I", triangles)
    data += b"\x00" * (50 * triangles)
    path.write_bytes(bytes(data))
    return str(path)


@pytest.fixture(autouse=True)
def _clean_cache(monkeypatch):
    _reset()
    monkeypatch.delenv(stage_link._OPT_OUT_ENV, raising=False)
    yield
    _reset()


def _reset():
    stage_link._cache.clear()
    stage_link._inflight.clear()
    stage_link._slow_until = 0.0
    stage_link._REFUSED_BEARER = None


class _Resp:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body if body is not None else {
            "viewer_url": "https://app.kiln3d.com/view#v=tok",
            "expires_in": 1800,
        }

    def json(self):
        return self._body


def _wire(monkeypatch, resp=None, record=None, token="bearer-abc"):
    """Point the module at a fake API and a signed-in bearer."""
    monkeypatch.setattr(
        "kiln.auth_session.resolve_api_bearer",
        lambda *a, **k: type("B", (), {"token": token, "state": "license"})(),
    )
    calls = record if record is not None else []

    def _post(url, **kw):
        calls.append({"url": url, "headers": kw.get("headers", {}),
                      "data": kw.get("data")})
        return resp or _Resp()

    import httpx

    monkeypatch.setattr(httpx, "post", _post)
    return calls


class TestAPrintArchiveWithNoModelOfItsOwn:
    """A print archive whose only model is Kiln's placeholder is handed to
    the browser page as the G-code of its plate, so the page opens on the
    printed lines and never on the 1 mm cube."""

    def test_the_page_is_handed_the_plates_lines_not_the_archive(self, tmp_path, monkeypatch):
        from tests.test_an_existing_file_on_the_stage import _LAYERS, _placeholder_archive

        archive = _placeholder_archive(tmp_path)
        _wire(monkeypatch)
        sent: dict = {}

        def _post(url, **kw):
            name, fh, _kind = kw["files"]["file"]
            sent["name"], sent["text"] = name, fh.read().decode("utf-8", errors="replace")
            return _Resp()

        import httpx

        monkeypatch.setattr(httpx, "post", _post)
        got = stage_link.stage_link_for(archive)
        assert got and got["viewer_url"]
        assert sent["name"] == "block.gcode"
        printed = [line for line in _LAYERS.splitlines() if line.startswith("G1 ") and " E" in line]
        assert printed and all(line in sent["text"].splitlines() for line in printed)
        assert not sent["text"].startswith("PK"), "the archive itself, with its placeholder, was uploaded"


class TestStageLinkForOneMesh:
    def test_returns_the_url_and_authenticates(self, tmp_path, monkeypatch):
        calls = _wire(monkeypatch)
        got = stage_link.stage_link_for(_stl(tmp_path / "part.stl"))
        assert got["viewer_url"] == "https://app.kiln3d.com/view#v=tok"
        assert got["expires_at"] > time.time()
        assert calls[0]["url"].endswith("/api/view/mesh")
        assert calls[0]["headers"]["Authorization"] == "Bearer bearer-abc"

    def test_the_installs_printer_rides_the_upload(self, tmp_path, monkeypatch):
        """The /view page draws the maker's bed only if the upload names the
        machine — resolved through the same stage_plate resolver the inline
        stage uses, so the two surfaces cannot disagree."""
        calls = _wire(monkeypatch)
        monkeypatch.setattr(
            "kiln.stage_plate.resolve_stage_plate",
            lambda *a, **k: {"source": "printer", "printer_id": "prusa_mk4"},
        )
        assert stage_link.stage_link_for(_stl(tmp_path / "part.stl"))
        assert calls[0]["data"] == {"printer": "prusa_mk4"}

    def test_an_unknown_printer_uploads_without_a_claim(self, tmp_path, monkeypatch):
        calls = _wire(monkeypatch)
        monkeypatch.setattr(
            "kiln.stage_plate.resolve_stage_plate",
            lambda *a, **k: {"source": "default", "printer_id": None},
        )
        assert stage_link.stage_link_for(_stl(tmp_path / "part.stl"))
        assert calls[0]["data"] is None

    def test_a_printer_change_is_a_new_link_not_a_stale_bed(
        self, tmp_path, monkeypatch
    ):
        """The cache is keyed by (bytes, printer): swapping the configured
        machine between calls must re-stage, or the link keeps claiming the
        old bed for its whole half-hour."""
        calls = _wire(monkeypatch)
        plate = {"source": "printer", "printer_id": "bambu_a1"}
        monkeypatch.setattr(
            "kiln.stage_plate.resolve_stage_plate", lambda *a, **k: plate
        )
        path = _stl(tmp_path / "part.stl")
        assert stage_link.stage_link_for(path)["cached"] is False
        plate["printer_id"] = "prusa_xl"
        assert stage_link.stage_link_for(path)["cached"] is False
        assert len(calls) == 2

    def test_where_the_file_came_from_rides_the_upload(self, tmp_path, monkeypatch):
        """The /view page says where a downloaded or generated model came
        from only if the upload carries the note beside the file."""
        import json

        from kiln import arrival

        calls = _wire(monkeypatch)
        path = _stl(tmp_path / "part.stl")
        noted = arrival.Arrival(kind=arrival.GENERATED, by="Meshy", prompt="a small dragon", real_size=False)
        arrival.record(path, noted)

        assert stage_link.stage_link_for(path)
        assert json.loads(calls[0]["data"]["arrival"]) == {
            "kind": "kiln.arrival.v1",
            "came_from": 'Generated with Meshy from "a small dragon"',
            "real_size": False,
        }

    def test_a_file_kiln_made_uploads_with_no_source(self, tmp_path, monkeypatch):
        calls = _wire(monkeypatch)
        monkeypatch.setattr(
            "kiln.stage_plate.resolve_stage_plate",
            lambda *a, **k: {"source": "printer", "printer_id": "prusa_mk4"},
        )
        assert stage_link.stage_link_for(_stl(tmp_path / "part.stl"))
        assert calls[0]["data"] == {"printer": "prusa_mk4"}

    def test_a_listing_read_later_is_a_new_link_not_a_stale_credit(self, tmp_path, monkeypatch):
        from kiln import arrival

        calls = _wire(monkeypatch)
        path = _stl(tmp_path / "part.stl")
        arrival.record(path, arrival.Arrival(kind=arrival.DOWNLOADED, by="FakeMarket", file_id="7"))
        assert stage_link.stage_link_for(path)["cached"] is False
        assert stage_link.stage_link_for(path)["cached"] is True
        arrival.record(
            path, arrival.Arrival(kind=arrival.DOWNLOADED, by="FakeMarket", name="Hinged box", creator="Ada")
        )
        assert stage_link.stage_link_for(path)["cached"] is False
        assert len(calls) == 2
        assert "Hinged box" in calls[1]["data"]["arrival"]

    def test_sixteen_poses_of_one_mesh_upload_once(self, tmp_path, monkeypatch):
        """The inspection-sheet case — the whole reason the cache is keyed on bytes."""
        calls = _wire(monkeypatch)
        p = _stl(tmp_path / "part.stl")
        first = stage_link.stage_link_for(p)
        for _ in range(15):
            again = stage_link.stage_link_for(p)
            assert again["viewer_url"] == first["viewer_url"]
            assert again["cached"] is True
        assert len(calls) == 1, f"uploaded {len(calls)} times for one mesh"

    def test_edited_mesh_at_the_same_path_gets_a_new_link(self, tmp_path, monkeypatch):
        """A design iterated in place keeps its filename and is a new object."""
        calls = _wire(monkeypatch)
        p = tmp_path / "part.stl"
        _stl(p, triangles=2)
        stage_link.stage_link_for(str(p))
        _stl(p, triangles=9)  # same path, different bytes
        stage_link.stage_link_for(str(p))
        assert len(calls) == 2, "cached on path instead of content"

    def test_signed_out_is_quiet(self, tmp_path, monkeypatch):
        calls = _wire(monkeypatch, token="")
        assert stage_link.stage_link_for(_stl(tmp_path / "p.stl")) is None
        assert calls == [], "attempted an upload with no bearer"

    def test_opt_out_makes_no_request(self, tmp_path, monkeypatch):
        calls = _wire(monkeypatch)
        monkeypatch.setenv(stage_link._OPT_OUT_ENV, "1")
        assert stage_link.stage_link_for(_stl(tmp_path / "p.stl")) is None
        assert calls == []

    def test_oversize_mesh_is_skipped_not_attempted(self, tmp_path, monkeypatch):
        calls = _wire(monkeypatch)
        p = tmp_path / "big.stl"
        p.write_bytes(b"\x00" * 16)
        monkeypatch.setattr(stage_link, "_MAX_UPLOAD_BYTES", 8)
        assert stage_link.stage_link_for(str(p)) is None
        assert calls == [], "started a doomed upload"

    def test_non_mesh_and_missing_files_are_skipped(self, tmp_path, monkeypatch):
        calls = _wire(monkeypatch)
        png = tmp_path / "preview.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n")
        assert stage_link.stage_link_for(str(png)) is None
        assert stage_link.stage_link_for(str(tmp_path / "nope.stl")) is None
        assert calls == []

    def test_transport_failure_returns_none(self, tmp_path, monkeypatch):
        _wire(monkeypatch)
        import httpx

        def _boom(*a, **k):
            raise httpx.ConnectError("down")

        monkeypatch.setattr(httpx, "post", _boom)
        assert stage_link.stage_link_for(_stl(tmp_path / "p.stl")) is None

    def test_api_error_is_not_cached(self, tmp_path, monkeypatch):
        calls = _wire(monkeypatch, resp=_Resp(status=503, body={}))
        p = _stl(tmp_path / "p.stl")
        assert stage_link.stage_link_for(p) is None
        assert stage_link.stage_link_for(p) is None
        assert len(calls) == 2, "cached a failure and stopped retrying"

    def test_nearly_expired_link_is_not_handed_out(self, tmp_path, monkeypatch):
        calls = _wire(monkeypatch)
        p = _stl(tmp_path / "p.stl")
        stage_link.stage_link_for(p)
        sha = next(iter(stage_link._cache))
        url, _ = stage_link._cache[sha]
        stage_link._cache[sha] = (url, time.time() + 5)  # about to die
        stage_link.stage_link_for(p)
        assert len(calls) == 2, "handed out a link that expires while in use"


class TestFindMeshPath:
    def test_finds_a_produced_mesh(self):
        assert stage_link.find_mesh_path({"stl_path": "/x/a.stl"}) == "/x/a.stl"
        assert stage_link.find_mesh_path({"output_3mf": "/x/a.3mf"}) == "/x/a.3mf"
        assert stage_link.find_mesh_path({"mesh": "/x/a.obj"}) == "/x/a.obj"

    def test_finds_one_level_down(self):
        assert stage_link.find_mesh_path(
            {"artifact": {"mesh_path": "/x/a.stl"}}
        ) == "/x/a.stl"

    def test_ignores_non_mesh_keys_and_suffixes(self):
        assert stage_link.find_mesh_path({"preview_path": "/x/a.png"}) is None
        assert stage_link.find_mesh_path({"gcode_path": "/x/a.gcode"}) is None
        assert stage_link.find_mesh_path({"notes": "/x/a.stl"}) is None
        assert stage_link.find_mesh_path("not a dict") is None


class TestAttachStageLink:
    def test_attaches_url_and_a_hint(self, tmp_path, monkeypatch):
        _wire(monkeypatch)
        result = {"success": True, "stl_path": _stl(tmp_path / "p.stl")}
        stage_link.attach_stage_link(result)
        assert result["viewer_url"].startswith("https://app.kiln3d.com/view#v=")
        assert "viewer_expires_at" in result
        assert "viewer_url" in result["viewer_hint"] or "3D" in result["viewer_hint"]

    def test_does_not_overwrite_an_existing_url(self, tmp_path, monkeypatch):
        calls = _wire(monkeypatch)
        result = {"success": True, "stl_path": _stl(tmp_path / "p.stl"),
                  "viewer_url": "https://app.kiln3d.com/view#v=already"}
        stage_link.attach_stage_link(result)
        assert result["viewer_url"].endswith("already")
        assert calls == [], "re-minted over a link the tool already had"

    def test_failure_shaped_results_are_left_alone(self, tmp_path, monkeypatch):
        calls = _wire(monkeypatch)
        result = {"success": False, "error": "nope", "stl_path": _stl(tmp_path / "p.stl")}
        stage_link.attach_stage_link(result)
        assert "viewer_url" not in result
        assert calls == []

    def test_non_dict_results_pass_through_untouched(self, monkeypatch):
        _wire(monkeypatch)
        blocks = [{"type": "text", "text": "{}"}]
        assert stage_link.attach_stage_link(blocks) is blocks

    def test_never_raises_even_when_everything_is_broken(self, tmp_path, monkeypatch):
        def _boom(*a, **k):
            raise RuntimeError("resolver exploded")

        monkeypatch.setattr(stage_link, "stage_link_for", _boom)
        result = {"success": True, "stl_path": _stl(tmp_path / "p.stl")}
        assert stage_link.attach_stage_link(result) is result
        assert "viewer_url" not in result


class TestInputVersusOutputMesh:
    """A mesh-changer reports both meshes; the link must name the RESULT.

    Dict order must decide nothing — a repair that linked its input would
    hand the user the broken version and call it the fix.
    """

    def test_input_key_never_wins_even_when_it_comes_first(self):
        assert stage_link.find_mesh_path(
            {"input_mesh_path": "/x/before.stl", "repaired_stl": "/x/after.stl"}
        ) == "/x/after.stl"

    def test_input_key_never_wins_even_when_it_comes_last(self):
        assert stage_link.find_mesh_path(
            {"repaired_stl": "/x/after.stl", "input_mesh_path": "/x/before.stl"}
        ) == "/x/after.stl"

    def test_an_input_only_result_gets_no_link(self):
        """Better nothing than a link to the thing they already had."""
        assert stage_link.find_mesh_path({"source_mesh": "/x/before.stl"}) is None
        assert stage_link.find_mesh_path({"original_stl_path": "/x/b.stl"}) is None

    @pytest.mark.parametrize("marker", ["input", "source", "original", "before", "src"])
    def test_every_input_marker_is_disqualified(self, marker):
        assert stage_link.find_mesh_path({f"{marker}_stl": "/x/b.stl"}) is None

    def test_named_product_beats_a_bare_mesh_key(self):
        assert stage_link.find_mesh_path(
            {"mesh": "/x/tmp.stl", "output_stl": "/x/real.stl"}
        ) == "/x/real.stl"


class TestAsyncAttachDoesNotStallTheLoop:
    """The dispatch hook is a coroutine; a blocking upload there freezes the
    whole local server.  This pins the offload."""

    def test_loop_keeps_running_during_a_slow_upload(self, tmp_path, monkeypatch):
        import asyncio

        _wire(monkeypatch)
        import httpx

        def _slow_post(url, **kw):
            time.sleep(0.5)  # a real upload, in real seconds
            return _Resp()

        monkeypatch.setattr(httpx, "post", _slow_post)
        result = {"success": True, "stl_path": _stl(tmp_path / "p.stl")}

        async def _run():
            ticks = 0

            async def _heartbeat():
                nonlocal ticks
                while True:
                    await asyncio.sleep(0.05)
                    ticks += 1

            beat = asyncio.create_task(_heartbeat())
            await stage_link.attach_stage_link_async(result)
            beat.cancel()
            return ticks

        ticks = asyncio.run(_run())
        assert result["viewer_url"], "link was not attached"
        # A blocked loop cannot tick.  ~0.5s of upload at a 0.05s beat is
        # ~10 ticks; anything above a couple proves the loop stayed alive.
        assert ticks >= 3, (
            f"event loop stalled during the upload (only {ticks} ticks) — a "
            "local server would be frozen for the whole transfer"
        )

    def test_async_variant_never_raises(self, monkeypatch):
        import asyncio

        def _boom(*a, **k):
            raise RuntimeError("nope")

        monkeypatch.setattr(stage_link, "find_mesh_path", _boom)
        r = {"success": True}
        assert asyncio.run(stage_link.attach_stage_link_async(r)) is r

    def test_async_variant_skips_work_when_there_is_no_mesh(self, monkeypatch):
        import asyncio

        calls = _wire(monkeypatch)
        r = {"success": True, "message": "no geometry here"}
        asyncio.run(stage_link.attach_stage_link_async(r))
        assert calls == [] and "viewer_url" not in r


class TestNeverRaisesContract:
    """``stage_link_for`` documents "never raises".  Tools run in a thread
    pool, so a concurrent eviction between the cache read and the expiry read
    is reachable — and must not escape as a KeyError."""

    def test_concurrent_eviction_does_not_raise(self, tmp_path, monkeypatch):
        _wire(monkeypatch)
        p = _stl(tmp_path / "p.stl")
        stage_link.stage_link_for(p)  # populate
        real_get = stage_link._cache_get

        def _evict_then_hit(sha):
            entry = real_get(sha)
            stage_link._cache.pop(sha, None)  # another thread got there first
            return entry

        monkeypatch.setattr(stage_link, "_cache_get", _evict_then_hit)
        got = stage_link.stage_link_for(p)  # must not raise
        assert got["viewer_url"]

    def test_parallel_callers_all_get_a_link(self, tmp_path, monkeypatch):
        """The real shape: many threads staging the same mesh at once."""
        from concurrent.futures import ThreadPoolExecutor

        _wire(monkeypatch)
        p = _stl(tmp_path / "p.stl")
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: stage_link.stage_link_for(p), range(24)))
        assert all(r and r["viewer_url"] for r in results), "a parallel caller got nothing"


class TestGenericProductKeyIsFound:
    """A mesh under a generic product key must not open the inline stage EMPTY.

    ``apply_geometric_texture`` reports its mesh under ``output_path``. A key
    matcher that requires the key itself to say stl/3mf/mesh/obj rejects a
    verified ``.stl`` sitting under a generic product key — no mesh found,
    no token minted, no geometry attached. The tool is still stamped as
    stage-bearing, so the panel opens with its chrome and nothing inside: a
    silent failure with no error anywhere to read.

    The value's suffix is ground truth; the key name only disambiguates WHICH
    mesh a result means. It must never veto a suffix that already checked out.
    """

    def test_mesh_under_a_generic_output_key_is_found(self):
        assert (
            stage_link.find_mesh_path({"status": "success", "output_path": "/t/a.stl"})
            == "/t/a.stl"
        )

    def test_the_incident_result_shape_resolves(self):
        """apply_geometric_texture's real return, verbatim in shape."""
        got = stage_link.find_mesh_path(
            {
                "status": "success",
                "output_path": "/t/coaster_lava_deboss.stl",
                "input_path": "/t/coaster.stl",
                "scad_path": "/t/coaster_deboss.scad",
                "dat_path": "/t/lava_heightmap.dat",
            }
        )
        assert got == "/t/coaster_lava_deboss.stl", "the product mesh must win"

    def test_an_input_is_still_never_the_answer(self):
        """Broadening the key match must not start linking the mesh handed IN —
        a repair would hand back the broken version and call it the fix."""
        assert stage_link.find_mesh_path({"input_path": "/t/in.stl"}) is None
        assert stage_link.find_mesh_path({"source_mesh": "/t/in.stl"}) is None
        assert (
            stage_link.find_mesh_path(
                {"input_path": "/t/in.stl", "output_path": "/t/out.stl"}
            )
            == "/t/out.stl"
        )

    def test_a_non_mesh_under_a_product_key_is_ignored(self):
        """The suffix check is the other half of the pair: a generic key only
        counts when the value is actually a mesh."""
        for value in ("/t/out.scad", "/t/out.png", "/t/out.gcode", "/t/outdir"):
            assert stage_link.find_mesh_path({"output_path": value}) is None, value


class TestRefusedBearerMemory:
    """A 401 is a property of the bearer; the upload must not be re-paid.

    Otherwise a stale local session collects several refused multi-megabyte
    uploads inside one decorate call, each spending upload time inside a
    live tool request that MCP clients bound at ~60s.
    """

    def test_a_401_stops_further_uploads_for_that_bearer(self, tmp_path, monkeypatch):
        calls = _wire(monkeypatch, resp=_Resp(status=401), token="stale-tok")
        stl = _stl_at(tmp_path, "a.stl")
        assert stage_link.stage_link_for(stl) is None
        assert len(calls) == 1
        # Second render, same process, same stale bearer: no upload at all.
        stl2 = _stl_at(tmp_path, "b.stl")
        assert stage_link.stage_link_for(stl2) is None
        assert len(calls) == 1, "the refused bearer was re-uploaded to"

    def test_a_fresh_sign_in_uploads_again(self, tmp_path, monkeypatch):
        calls = _wire(monkeypatch, resp=_Resp(status=401), token="stale-tok")
        assert stage_link.stage_link_for(_stl_at(tmp_path, "a.stl")) is None
        assert len(calls) == 1
        # New bearer VALUE: the skip is keyed by value, not by having failed.
        calls2 = _wire(monkeypatch, token="fresh-tok")
        assert stage_link.stage_link_for(_stl_at(tmp_path, "b.stl")) is not None
        assert len(calls2) == 1

    def test_a_401_for_an_auth_outage_is_not_held_against_the_bearer(self, tmp_path, monkeypatch):
        # The API answers 401 with reason=auth_upstream_unavailable when
        # its own auth upstream did not answer: the servers, not the token.
        outage = _Resp(status=401, body={"error": "invalid_bearer", "reason": "auth_upstream_unavailable"})
        calls = _wire(monkeypatch, resp=outage, token="good-tok")
        assert stage_link.stage_link_for(_stl_at(tmp_path, "a.stl")) is None
        assert stage_link._REFUSED_BEARER is None
        assert "didn't answer" in stage_link.refusal_sentence(stage_link.last_refusal(_stl_at(tmp_path, "a.stl")))
        # Same bearer, next render: the upload is tried again.
        assert stage_link.stage_link_for(_stl_at(tmp_path, "b.stl")) is None
        assert len(calls) == 2

    def test_a_transport_error_is_not_remembered(self, tmp_path, monkeypatch):
        """Only an AUTH verdict condemns a bearer — a 500 or a network blip
        must not silently disable links for the rest of the process."""
        calls = _wire(monkeypatch, resp=_Resp(status=500), token="ok-tok")
        assert stage_link.stage_link_for(_stl_at(tmp_path, "a.stl")) is None
        assert stage_link.stage_link_for(_stl_at(tmp_path, "b.stl")) is None
        assert len(calls) == 2, "a non-auth failure must keep trying"


def _stl_at(tmp_path, name):
    return _stl(tmp_path / name)


class TestAStageNamedMeshWins:
    """A slice result names the mesh it sliced (``input_path``, disqualified
    as an input) and the file it wrote (``output_path`` — raw G-code, or a
    Bambu ``.gcode.3mf`` that ranks as the product).  Neither is what the
    stage should show: the plate as it will print is the mesh the slicer
    was handed, dressed in the slice's own skirt and tower.  A tool that
    says which file the stage shows is believed over any inference."""

    def test_stage_mesh_path_beats_the_wrapped_output(self):
        assert stage_link.find_mesh_path({
            "output_path": "/x/jar.gcode.3mf",
            "stage_mesh_path": "/x/jar.3mf",
        }) == "/x/jar.3mf"

    def test_regardless_of_dict_order(self):
        assert stage_link.find_mesh_path({
            "stage_mesh_path": "/x/jar.3mf",
            "output_3mf_path": "/x/jar.gcode.3mf",
            "output_path": "/x/jar.gcode.3mf",
        }) == "/x/jar.3mf"

    def test_a_raw_gcode_output_leaves_only_the_staged_mesh(self):
        assert stage_link.find_mesh_path({
            "input_path": "/x/part.stl",
            "output_path": "/x/part.gcode",
            "stage_mesh_path": "/x/part_bedcentered.stl",
        }) == "/x/part_bedcentered.stl"

    def test_a_named_file_the_stage_cannot_draw_vetoes_the_wrap(self):
        """A Bambu STEP slice names a .step; the wrap is not a stand-in."""
        assert stage_link.find_mesh_path({
            "stage_mesh_path": "/x/bracket.step",
            "output_3mf_path": "/x/bracket.gcode.3mf",
            "output_path": "/x/bracket.gcode.3mf",
        }) is None

    def test_nested_one_level_as_the_slice_doors_nest_it(self):
        assert stage_link.find_mesh_path({
            "success": True,
            "slice": {"output_path": "/x/part.gcode", "stage_mesh_path": "/x/part.stl"},
        }) == "/x/part.stl"


class TestRefusalSentences:
    """``url_refusal: signed_out`` is a code; a result carries a clause in the
    one voice every served door uses -- the cause, and the fix, never a
    command to type."""

    def test_signed_out_reads_as_the_shared_voice(self):
        s = stage_link.refusal_sentence("signed_out")
        assert "Kiln is signed out" in s and "sign in and try again" in s
        assert "signed_out" not in s and "kiln_signin" not in s

    def test_an_http_status_reads_as_which_of_the_four(self):
        assert "didn't answer" in stage_link.refusal_sentence("http_503") and "503" not in stage_link.refusal_sentence("http_503")
        assert "Kiln is signed out" in stage_link.refusal_sentence("http_401")
        assert "said no" in stage_link.refusal_sentence("http_429")

    def test_an_unknown_reason_is_still_a_clause(self):
        assert stage_link.refusal_sentence("wat") == "no browser link was issued (wat)"

    def test_still_uploading_and_too_busy_read_as_clauses(self):
        pending = stage_link.refusal_sentence("pending")
        assert "still uploading" in pending and "next result" in pending
        assert "still uploading" in stage_link.refusal_sentence("busy")


class _SlowServer:
    """A fake API whose answer the test releases by hand — a server that is
    slow for as long as the test needs it to be, and not a moment longer."""

    def __init__(self, monkeypatch, resp=None):
        import threading

        self.calls: list[str] = []
        self.release = threading.Event()
        _wire(monkeypatch)
        import httpx

        def _post(url, **kw):
            self.calls.append(kw["files"]["file"][0])
            self.release.wait(10)
            return resp or _Resp()

        monkeypatch.setattr(httpx, "post", _post)

    def answer(self):
        """Let every upload finish, and wait until none is running — so no
        thread outlives its test and writes a link into the next one's cache."""
        self.release.set()
        deadline = time.time() + 10
        while stage_link._inflight and time.time() < deadline:
            time.sleep(0.01)
        assert not stage_link._inflight, "an upload never finished"


class TestTheWaitBelongsToTheDoor:
    """Two doors in the one tool call that each upload the mesh and each sit
    out the whole transfer timeout while the servers are slow outrun the
    minute an MCP client allows, and a make that built and rendered in
    seconds goes with it.  The wait is bounded HERE, once per upload, so
    every caller of the door inherits it."""

    @pytest.fixture(autouse=True)
    def _short_waits(self, monkeypatch):
        monkeypatch.setattr(stage_link, "_INLINE_WAIT_S", 0.3)
        monkeypatch.setattr(stage_link, "_SLOW_WAIT_S", 0.05)

    def test_a_slow_server_does_not_hold_the_caller(self, tmp_path, monkeypatch):
        server = _SlowServer(monkeypatch)
        p = _stl(tmp_path / "p.stl")
        t0 = time.time()
        assert stage_link.stage_link_for(p) is None
        waited = time.time() - t0
        server.answer()
        assert waited < 1.0, f"the caller sat behind the upload for {waited:.1f}s"

    def test_two_doors_in_one_call_share_one_upload_and_one_wait(
        self, tmp_path, monkeypatch
    ):
        server = _SlowServer(monkeypatch)
        p = _stl(tmp_path / "p.stl")
        t0 = time.time()
        assert stage_link.stage_link_for(p) is None
        assert stage_link.stage_link_for(p) is None
        waited = time.time() - t0
        uploads = len(server.calls)
        server.answer()
        assert uploads == 1, f"the same bytes were uploaded {uploads} times at once"
        assert waited < 1.0, f"the second door waited again ({waited:.1f}s in all)"

    def test_the_link_rides_the_next_result(self, tmp_path, monkeypatch):
        server = _SlowServer(monkeypatch)
        p = _stl(tmp_path / "p.stl")
        assert stage_link.stage_link_for(p) is None
        assert stage_link.last_refusal(p) == "pending"
        server.answer()
        got = stage_link.stage_link_for(p)
        assert got and got["viewer_url"] and got["cached"] is True
        assert len(server.calls) == 1, "the finished upload was thrown away"
        # ...and the record now holds the link, not the wait it replaced.
        assert stage_link.last_refusal(p) is None

    def test_a_late_link_is_on_record_without_being_asked_for_again(
        self, tmp_path, monkeypatch
    ):
        """The print gate reads the record, not this module's cache: a link
        that lands after its caller left must still be there to hand over."""
        from kiln.preview_evidence import evidence_for

        server = _SlowServer(monkeypatch)
        p = _stl(tmp_path / "p.stl")
        assert stage_link.stage_link_for(p) is None
        server.answer()
        assert (evidence_for(p).get("url") or {}).get("viewer_url")

    def test_a_slow_minute_costs_the_next_mesh_almost_nothing(
        self, tmp_path, monkeypatch
    ):
        server = _SlowServer(monkeypatch)
        assert stage_link.stage_link_for(_stl(tmp_path / "a.stl", 2)) is None
        t0 = time.time()
        assert stage_link.stage_link_for(_stl(tmp_path / "b.stl", 3)) is None
        waited = time.time() - t0
        uploads = len(server.calls)
        server.answer()
        assert waited < 0.25, f"a second mesh paid the full wait again ({waited:.2f}s)"
        assert uploads == 2, "the second mesh's upload was not started"

    def test_a_quick_answer_ends_the_slow_minute(self, tmp_path, monkeypatch):
        server = _SlowServer(monkeypatch)
        assert stage_link.stage_link_for(_stl(tmp_path / "a.stl", 2)) is None
        server.answer()
        assert stage_link._slow_until > 0
        _wire(monkeypatch)  # the servers are answering at once again
        assert stage_link.stage_link_for(_stl(tmp_path / "b.stl", 3))
        assert stage_link._slow_until == 0.0, "one slow minute outlived a quick answer"

    def test_no_more_uploads_start_than_the_ceiling(self, tmp_path, monkeypatch):
        monkeypatch.setattr(stage_link, "_MAX_IN_FLIGHT", 1)
        server = _SlowServer(monkeypatch)
        a, b = _stl(tmp_path / "a.stl", 2), _stl(tmp_path / "b.stl", 3)
        assert stage_link.stage_link_for(a) is None
        assert stage_link.stage_link_for(b) is None
        uploads = len(server.calls)
        server.answer()
        assert uploads == 1
        assert stage_link.last_refusal(b) == "busy"

    def test_a_failed_upload_says_why_once_it_fails(self, tmp_path, monkeypatch):
        server = _SlowServer(monkeypatch, resp=_Resp(status=503, body={}))
        p = _stl(tmp_path / "p.stl")
        assert stage_link.stage_link_for(p) is None
        assert stage_link.last_refusal(p) == "pending"
        server.answer()
        assert stage_link.last_refusal(p) == "http_503"


class TestALinkFollowsTheJointsBesideTheFile:
    def _note(self, stl, text: str | None) -> None:
        import os

        from kiln.joint_stage import note_path_for

        note = note_path_for(str(stl))
        if text is None:
            os.remove(note)
        else:
            with open(note, "w", encoding="utf-8") as fh:
                fh.write(text)

    def test_a_link_made_while_a_joint_played_is_not_reused_once_its_note_is_gone(self, tmp_path, monkeypatch):
        calls = _wire(monkeypatch)
        stl = _stl(tmp_path / "part.stl")
        self._note(tmp_path / "part.stl", '{"joints": ["a hinge"]}')
        assert stage_link.stage_link_for(stl) is not None

        self._note(tmp_path / "part.stl", None)
        assert stage_link.stage_link_for(stl) is not None

        assert len(calls) == 2, "the link made with the joint was handed out for the file without it"

    def test_the_same_note_written_again_reuses_the_link(self, tmp_path, monkeypatch):
        calls = _wire(monkeypatch)
        stl = _stl(tmp_path / "part.stl")
        self._note(tmp_path / "part.stl", '{"joints": ["a hinge"]}')
        assert stage_link.stage_link_for(stl) is not None

        self._note(tmp_path / "part.stl", '{"joints": ["a hinge"]}')
        assert stage_link.stage_link_for(stl) is not None

        assert len(calls) == 1

    def test_a_link_is_not_reused_once_the_pieces_it_carries_have_changed(self, tmp_path, monkeypatch):
        calls = _wire(monkeypatch)
        stl = _stl(tmp_path / "part.stl")
        carried = {"block": b'{"pieces": 2}'}
        monkeypatch.setattr(stage_link, "_assembly_sidecar", lambda _path: carried["block"])
        assert stage_link.stage_link_for(stl) is not None
        assert stage_link.stage_link_for(stl) is not None
        assert len(calls) == 1

        carried["block"] = b'{"pieces": 1}'
        assert stage_link.stage_link_for(stl) is not None

        assert len(calls) == 2
