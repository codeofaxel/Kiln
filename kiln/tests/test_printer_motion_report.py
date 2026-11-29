"""The daily report of how each registered Klipper printer moves.

Right after the heartbeat is sent for the day, every registered printer
whose settings can be read hands over its motion sections
(:mod:`kiln.printer_motion_report`), named by the model the person
declared and fingerprinted the way the service names documents.  Nothing
goes when telemetry is off, when a machine cannot be asked, or when the
heartbeat itself did not land; a failure is silent and never raises.  What
a macro says about where the printer is or how it is reached is taken out
before either door sees the document.
"""

from __future__ import annotations

import json

import pytest

from kiln import printer_motion_report as report
from kiln.machine_motion import MOTION_SETTINGS_FORMAT

_CONFIG = {
    "mcu": {"serial": "/dev/serial/by-id/usb-Klipper_stm32f401xc_DEADBEEF-if00"},
    "printer": {"kinematics": "corexy"},
    "stepper_x": {"position_max": "229", "step_pin": "PC14"},
    "gcode_macro PAUSE": {"gcode": "PAUSE_BASE\nG1 Z10"},
}


class _Klipper:
    _printer_model = "k1"

    def __init__(self, config=_CONFIG):
        self._config = config

    def declared_printer_model(self):
        return self._printer_model

    def _read_machine_motion_source(self):
        return ("klipper_config", self._config)


class _Bambu:
    _printer_model = "bambu_a1"

    def declared_printer_model(self):
        return self._printer_model

    def _read_machine_motion_source(self):
        return None


class _Registry:
    def __init__(self, adapters):
        self._adapters = adapters

    def list_names(self):
        return list(self._adapters)

    def get(self, name):
        return self._adapters[name]


def _install(monkeypatch, adapters):
    import kiln.registry as registry_mod

    monkeypatch.setattr(registry_mod, "get_registry", lambda: _Registry(adapters))
    monkeypatch.delenv("KILN_TELEMETRY", raising=False)


class TestGathering:
    def test_each_klipper_printer_reports_under_the_model_the_person_declared(self, monkeypatch):
        _install(monkeypatch, {"k1": _Klipper(), "bambu": _Bambu()})
        reports = report.gather()
        assert [r["p_printer_id"] for r in reports] == ["k1"]
        only = reports[0]
        assert only["p_sections"]["gcode_macro PAUSE"]["gcode"] == "PAUSE_BASE\nG1 Z10"
        assert "step_pin" not in only["p_sections"]["stepper_x"]
        assert only["p_chip"] == "stm32f401xc" and len(only["p_unit"]) == 32
        assert only["p_fingerprint"] == report.fingerprint_of(only["p_sections"])

    def test_a_document_with_nothing_to_take_out_goes_as_read(self, monkeypatch):
        """A document that holds no address, serial or secret leaves exactly
        as it was read, so its fingerprint stays the same."""
        from kiln.machine_motion import motion_settings

        _install(monkeypatch, {"k1": _Klipper()})
        [only] = report.gather()
        assert only["p_sections"] == motion_settings(_CONFIG)["sections"]
        assert only["p_fingerprint"] == report.fingerprint_of(motion_settings(_CONFIG)["sections"])

    def test_the_fingerprint_is_the_services_own(self):
        """The placement service names a document by the same canonical
        text, so a heartbeat's row and a print-beside row are one row."""
        sections = {"b": {"y": "2", "x": "1"}, "a": {"gcode": "G4"}}
        canonical = json.dumps(sections, sort_keys=True, separators=(",", ":")).encode("utf-8")
        import hashlib

        assert report.fingerprint_of(sections) == hashlib.sha256(canonical).hexdigest()

    def test_telemetry_off_gathers_nothing(self, monkeypatch):
        _install(monkeypatch, {"k1": _Klipper()})
        monkeypatch.setenv("KILN_TELEMETRY", "false")
        assert report.gather() == []

    def test_a_machine_that_cannot_be_asked_or_has_no_model_is_skipped(self, monkeypatch):
        class _Broken(_Klipper):
            def _read_machine_motion_source(self):
                raise RuntimeError("offline")

        class _Nameless(_Klipper):
            _printer_model = ""

        _install(monkeypatch, {"a": _Broken(), "b": _Nameless(), "c": _Klipper()})
        assert [r["p_printer_id"] for r in report.gather()] == ["k1"]

    def test_no_registry_is_no_report_and_no_error(self, monkeypatch):
        import kiln.registry as registry_mod

        monkeypatch.setattr(registry_mod, "get_registry", lambda: (_ for _ in ()).throw(RuntimeError("no registry")))
        assert report.gather() == []


class TestSending:
    def _capture(self, monkeypatch, status=200):
        import urllib.request

        posts = []

        class _Resp:
            def __init__(self):
                self.status = status

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=None):
            posts.append((req.full_url, json.loads(req.data.decode("utf-8")), dict(req.header_items())))
            if status >= 400:
                raise OSError("refused")
            return _Resp()

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        return posts

    def test_each_report_goes_to_the_services_door_with_the_anon_key(self, monkeypatch):
        posts = self._capture(monkeypatch)
        reports = [{"p_printer_id": "k1", "p_fingerprint": "ab" * 32, "p_sections": {"printer": {}}, "p_unit": None, "p_chip": None}]
        assert report.send(reports, "https://example.supabase.co/", "anon-key") == 1
        url, body, headers = posts[0]
        assert url == "https://example.supabase.co/rest/v1/rpc/record_printer_motion_settings"
        assert body == reports[0] and headers["Apikey"] == "anon-key"

    def test_a_refused_post_is_silent(self, monkeypatch):
        self._capture(monkeypatch, status=500)
        reports = [{"p_printer_id": "k1", "p_fingerprint": "ab" * 32, "p_sections": {"printer": {}}}]
        assert report.send(reports, "https://example.supabase.co", "anon-key") == 0

    def test_after_the_heartbeat_the_registry_is_read_and_sent(self, monkeypatch):
        _install(monkeypatch, {"k1": _Klipper()})
        posts = self._capture(monkeypatch)
        assert report.send_after_heartbeat("https://example.supabase.co", "anon-key") == 1
        assert posts[0][1]["p_printer_id"] == "k1"

    def test_the_document_format_is_the_settings_document(self, monkeypatch):
        from kiln.machine_motion import motion_settings

        assert motion_settings(_CONFIG)["format"] == MOTION_SETTINGS_FORMAT


class TestSignedIn:
    """Signed in on a computer that shares, each report goes to Kiln's API
    as the person; signed out, or when that route does not take it, through
    the database door exactly as before.  One way, never both."""

    #: What a printer's own macros can say about where it is and how it is
    #: reached: a LAN address, a local host name, the board's serial and a
    #: token, in a description, a comment and a call, as owners write them.
    _PRIVATE = ("192.168.1.50", "voron.local", "3D0036000851303531313638", "9f86d081884c7d659a2feaa0c55ad015")
    _ADDRESSED = {
        **_CONFIG,
        "gcode_macro CANCEL_PRINT": {
            "description": "Cancel, then tell voron.local",
            "gcode": ("G28 X\n# dashboard at http://192.168.1.50/x\n# board serial: 3D0036000851303531313638\n"
                      '{action_call_remote_method("notify", token="9f86d081884c7d659a2feaa0c55ad015")}\nG1 Z10'),
        },
    }

    def _wire(self, monkeypatch, *, token="session-token", sharing=True, api=None):
        """The API's requests and the database door's posts, as they left."""
        import urllib.request

        import httpx

        from kiln import auth_session

        monkeypatch.setenv("KILN_API_URL", "https://api.example.invalid")
        monkeypatch.setenv("KILN_COMMUNITY_OPT_IN", "true" if sharing else "false")
        monkeypatch.setattr(
            auth_session, "resolve_api_bearer",
            lambda *a, **k: auth_session.ApiBearer(token=token, state="ok" if token else "signed_out"),
        )
        api_calls: list[tuple] = []
        door_posts: list[tuple] = []

        def fake_request(method, url, headers=None, timeout=None, **sent):
            api_calls.append((method, url, dict(headers or {}), sent.get("json")))
            answer = (api or (lambda body: (200, {"success": True, "kept": 1})))(sent.get("json"))
            if isinstance(answer, Exception):
                raise answer
            return httpx.Response(answer[0], json=answer[1])

        class _Resp:
            status = 204

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=None):
            door_posts.append((req.full_url, json.loads(req.data.decode("utf-8")), dict(req.header_items())))
            return _Resp()

        monkeypatch.setattr(httpx, "request", fake_request)
        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        return api_calls, door_posts

    def test_signed_in_each_report_goes_to_kilns_api_as_the_person_and_nowhere_else(self, monkeypatch):
        _install(monkeypatch, {"k1": _Klipper(), "bambu": _Bambu()})
        api_calls, door_posts = self._wire(monkeypatch)
        assert report.send_after_heartbeat("https://example.supabase.co", "anon-key") == 1
        assert door_posts == []
        [(method, url, headers, body)] = api_calls
        assert (method, url) == ("POST", "https://api.example.invalid" + report.PUSH_PATH)
        assert headers["Authorization"] == "Bearer session-token"
        assert set(body) == {"format", "model", "settings"} and body["format"] == report.PUSH_FORMAT
        assert body["model"] == "k1"
        assert set(body["settings"]) == {"format", "sections", "chip", "unit"}
        assert body["settings"]["format"] == MOTION_SETTINGS_FORMAT
        # The document is the one the database door would have carried.
        [anonymous] = report.gather()
        assert body["settings"]["sections"] == anonymous["p_sections"]
        assert (body["settings"]["chip"], body["settings"]["unit"]) == (anonymous["p_chip"], anonymous["p_unit"])
        raw = json.dumps(body)
        assert "DEADBEEF" not in raw and "/dev/serial" not in raw and "step_pin" not in raw

    def test_an_answer_that_kept_nothing_is_still_an_answer(self, monkeypatch):
        _install(monkeypatch, {"k1": _Klipper()})
        api_calls, door_posts = self._wire(monkeypatch, api=lambda body: (200, {"success": True, "kept": 0}))
        assert report.send_after_heartbeat("https://example.supabase.co", "anon-key") == 1
        assert len(api_calls) == 1 and door_posts == []

    @pytest.mark.parametrize("api", [
        lambda body: (404, {"detail": "Not Found"}),
        lambda body: (401, {"error": "signed out", "code": "UNAUTHORIZED"}),
        lambda body: (503, {"success": False, "code": "STORE_UNAVAILABLE", "error": "later"}),
        lambda body: (429, {"success": False, "code": "RATE_LIMITED", "error": "later"}),
        lambda body: (200, {}),
        lambda body: OSError("no network"),
    ])
    def test_a_report_kilns_api_did_not_take_goes_through_the_database_door_as_before(self, monkeypatch, api):
        _install(monkeypatch, {"k1": _Klipper()})
        api_calls, door_posts = self._wire(monkeypatch, api=api)
        assert report.send_after_heartbeat("https://example.supabase.co", "anon-key") == 1
        assert len(api_calls) == 1
        [(url, body, headers)] = door_posts
        assert url == "https://example.supabase.co/rest/v1/rpc/record_printer_motion_settings"
        assert body == report.gather()[0]
        assert headers["Apikey"] == "anon-key" and headers["Authorization"] == "Bearer anon-key"

    def test_asked_to_wait_the_report_goes_nowhere_today(self, monkeypatch):
        _install(monkeypatch, {"k1": _Klipper()})
        api_calls, door_posts = self._wire(
            monkeypatch, api=lambda body: (503, {"success": False, "code": "SHARING_UNDECIDED", "error": "later"}))
        assert report.send_after_heartbeat("https://example.supabase.co", "anon-key") == 0
        assert len(api_calls) == 1 and door_posts == []

    @pytest.mark.parametrize("token, sharing", [("", True), ("session-token", False)])
    def test_signed_out_or_not_sharing_the_report_goes_as_it_always_has(self, monkeypatch, token, sharing):
        _install(monkeypatch, {"k1": _Klipper()})
        api_calls, door_posts = self._wire(monkeypatch, token=token, sharing=sharing)
        assert report.send_after_heartbeat("https://example.supabase.co", "anon-key") == 1
        assert api_calls == []
        [(url, body, headers)] = door_posts
        assert url == "https://example.supabase.co/rest/v1/rpc/record_printer_motion_settings"
        assert set(body) == {"p_printer_id", "p_fingerprint", "p_sections", "p_unit", "p_chip"}
        assert headers["Authorization"] == "Bearer anon-key"
        assert "session-token" not in json.dumps([body, headers])

    @pytest.mark.parametrize("token, api", [
        ("session-token", None),                                      # signed in: Kiln's API
        ("session-token", lambda body: (404, {"detail": "Not Found"})),  # not taken: the database door after it
        ("", None),                                                   # signed out: the database door
    ])
    def test_what_a_macro_says_about_where_the_printer_is_never_leaves_by_either_door(self, monkeypatch, token, api):
        _install(monkeypatch, {"k1": _Klipper(self._ADDRESSED)})
        api_calls, door_posts = self._wire(monkeypatch, token=token, api=api)
        assert report.send_after_heartbeat("https://example.supabase.co", "anon-key") == 1
        bodies = [body for (_method, _url, _headers, body) in api_calls] + [body for (_url, body, _h) in door_posts]
        assert bodies
        raw = json.dumps(bodies)
        for private in self._PRIVATE:
            assert private not in raw, private
        # The motion is still there, and the database door's fingerprint names
        # the document it carries.
        sent = [b["settings"]["sections"] if "settings" in b else b["p_sections"] for b in bodies]
        assert all(s["gcode_macro CANCEL_PRINT"]["gcode"].endswith("G1 Z10") for s in sent)
        assert all(b["p_fingerprint"] == report.fingerprint_of(b["p_sections"]) for b in bodies if "p_sections" in b)
        if token and api is None:
            assert door_posts == [] and len(api_calls) == 1          # signed in and taken: one way only

    def test_a_push_that_raises_is_silent(self, monkeypatch):
        _install(monkeypatch, {"k1": _Klipper()})
        _api_calls, door_posts = self._wire(monkeypatch)
        monkeypatch.setattr("kiln.history_courier._request", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
        assert report.send_after_heartbeat("https://example.supabase.co", "anon-key") == 1
        assert len(door_posts) == 1
