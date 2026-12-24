"""Always allow turned on from the account page follows a printer's rename.

The account's record names the printer by name.  This computer's copy of it
holds the machine.  At a rename the computer asks the account to carry its
record to the new name, for that machine, and the copy follows only when the
account says it did.

WHAT THIS PINS
--------------
* the account is told, once, which printer its record is for, as the copy is
  made or met; a start, and the reads before it, say which machine they are
  aimed at;
* a rename the account carries leaves always allow on: the copy names the new
  name, nothing is closed, and the report says so;
* whatever the account does not carry (a refusal, an account that does not
  know the question, no answer, a record down for another machine, a copy for
  another machine) is turned off and told, exactly as before;
* when this computer cannot write the copy after the account carried, the
  account is asked to carry back, and the rename is undone whole.

The real door and the real account calls; the account's answers are given
here, as its routes give them, at an address on this computer.
"""

from __future__ import annotations

import time
from typing import Any

import pytest

from kiln import bridge_client, consent_windows
from kiln.consent_windows import SOURCE_WEB, Window
from kiln.printer_rename import RenameRefused, rename_printer
from tests._account_bench import NOWHERE
from tests.test_printer_rename import NEW, OLD, _saved, bench  # noqa: F401

ROUTE = "/api/print-authority"
COMPUTER = "c0" * 16
GRANT = "dlg_page"
#: The account calls as they are, before the bench stands in for them.
_REAL = {
    name: getattr(bridge_client, name)
    for name in ("account_signed_out", "delegations_naming", "always_allow_grants", "rename_on_account")
}


class _Answer:
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status_code, self._body = status, body

    def json(self) -> dict[str, Any]:
        return self._body


class Account:
    """The account's side: one always-allow record for this computer, and
    the answers its routes give."""

    def __init__(self, printer: str = OLD) -> None:
        self.grant: dict[str, Any] = {
            "id": GRANT, "always": True, "live": True, "grantee": f"machine:{COMPUTER}", "printers": [printer],
            "grantor": "account:me", "issued_at_epoch": 1.0, "machine_code": "", "renames": [],
        }
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.revoked: list[str] = []
        self.knows_the_questions = True
        self.refuses = ""
        self.answers = True
        self.records_moved: list[tuple[str, str]] = []

    def said(self, path_end: str) -> list[dict[str, Any]]:
        return [body for _m, path, body in self.calls if path.endswith(path_end)]

    def request(self, method: str, url: str, **kw: Any) -> _Answer:
        assert url.startswith(NOWHERE), url
        path = url.removeprefix(NOWHERE)
        body = dict(kw.get("json") or kw.get("params") or {})
        self.calls.append((method, path, body))
        if not self.answers:
            raise ConnectionError("nobody is there")
        if (method, path) == ("GET", f"{ROUTE}/delegations"):
            return _Answer(200, {"success": True, "delegations": [dict(self.grant)]})
        if (method, path) == ("GET", f"{ROUTE}/may-i-print"):
            covered = (
                self.grant["live"] and body["printer_name"].lower() == self.grant["printers"][0].lower()
                and (not self.grant["machine_code"] or body.get("machine_code") == self.grant["machine_code"])
            )
            authority = {"kind": "machine_always", "id": GRANT, "grantor": "account:me"} if covered else None
            return _Answer(200, {"success": True, "allowed": bool(covered), "authority": authority})
        if (method, path) == ("POST", f"{ROUTE}/delegations/{GRANT}/revoke"):
            self.revoked.append(str(body.get("reason") or ""))
            self.grant["live"] = False
            return _Answer(200, {"success": True})
        if (method, path) == ("POST", "/api/printers/rename"):
            self.records_moved.append((body["old_name"], body["new_name"]))
            return _Answer(200, {"success": True})
        if not self.knows_the_questions:
            return _Answer(404, {"detail": "Not Found"})
        if self.refuses:
            return _Answer(403 if self.refuses == "tier_required" else 409, {"success": False, "error": self.refuses})
        if (method, path) == ("POST", f"{ROUTE}/delegations/{GRANT}/bind"):
            if body["printer_name"].lower() != self.grant["printers"][0].lower():
                return _Answer(409, {"success": False, "error": "not_this_name"})
            if self.grant["machine_code"] not in ("", body["machine_code"]):
                return _Answer(409, {"success": False, "error": "bound_to_another"})
            self.grant["machine_code"] = body["machine_code"]
            return _Answer(200, {"success": True, "delegation": dict(self.grant)})
        if (method, path) == ("POST", f"{ROUTE}/delegations/{GRANT}/renamed"):
            if not self.grant["live"]:
                return _Answer(409, {"success": False, "error": "delegation_revoked"})
            if self.grant["machine_code"] != body["machine_code"]:
                return _Answer(409, {"success": False, "error": "another_machine"})
            if body["seq"] != len(self.grant["renames"]):
                return _Answer(409, {"success": False, "error": "stale"})
            if body["old_name"].lower() != self.grant["printers"][0].lower():
                return _Answer(409, {"success": False, "error": "not_this_name"})
            self.grant["printers"] = [body["new_name"]]
            self.grant["renames"] = [*self.grant["renames"], {"old_name": body["old_name"], "new_name": body["new_name"]}]
            return _Answer(200, {"success": True, "delegation": dict(self.grant)})
        raise ConnectionError(f"nothing here answers {method} {path}")

    def post(self, url: str, **kw: Any) -> _Answer:
        return self.request("POST", url, **kw)


@pytest.fixture
def home(bench, monkeypatch):  # noqa: F811
    """The bench's printer, on a computer signed in to an account that holds
    always allow for it, with the copy of that record already here."""
    import requests

    from kiln.outbound_guard import machine_code

    account = Account()
    for name, real in _REAL.items():
        monkeypatch.setattr(bridge_client, name, real)
    monkeypatch.setattr(bridge_client, "account_signed_out", lambda: False)
    monkeypatch.setattr(bridge_client, "account_bearer", lambda: "a-sign-in")
    monkeypatch.setattr(bridge_client, "_machine_id", lambda: COMPUTER)
    monkeypatch.setenv("KILN_API_URL", NOWHERE)
    monkeypatch.setattr(requests, "request", account.request)
    monkeypatch.setattr(requests, "post", account.post)
    monkeypatch.setattr(consent_windows, "_said_at", {})
    consent_windows._write([
        *consent_windows.all_windows(),
        Window(id="w_copy", set_by="account:me", set_at=time.time(), until=None, scope=(OLD,), source=SOURCE_WEB,
               always=True, machine=bench["machine"], account_grant=GRANT),
    ])
    return {**bench, "account": account, "code": machine_code(bench["machine"])}


def _copy() -> Window:
    [copy] = [w for w in consent_windows.all_windows() if w.id == "w_copy"]
    return copy


class TestTheAccountIsToldWhichPrinter:
    def test_a_copy_tells_the_account_once_and_remembers_that_it_did(self, home):
        account = home["account"]
        consent_windows.sync_account_always()
        assert account.said("/bind") == [{"machine_code": home["code"], "printer_name": OLD}]
        assert home["code"].startswith("id:") and home["machine"] not in str(account.calls)
        assert _copy().account_bound is True and account.grant["machine_code"] == home["code"]
        consent_windows.sync_account_always()
        consent_windows.mirror_account_always(grant_id=GRANT, printer_name=OLD, set_by="account:me", set_at=1.0)
        assert len(account.said("/bind")) == 1

    def test_a_new_copy_tells_it_as_it_is_made(self, home):
        consent_windows._write([w for w in consent_windows.all_windows() if w.id != "w_copy"])
        made = consent_windows.mirror_account_always(grant_id=GRANT, printer_name=OLD, set_by="account:me", set_at=1.0)
        assert made is not None and made.account_bound is True and made.machine == home["machine"]
        assert home["account"].said("/bind") == [{"machine_code": home["code"], "printer_name": OLD}]

    def test_an_account_that_does_not_know_the_question_is_asked_again_only_later(self, home, monkeypatch):
        account = home["account"]
        account.knows_the_questions = False
        consent_windows.sync_account_always()
        consent_windows.sync_account_always()
        assert len(account.said("/bind")) == 1 and _copy().account_bound is False
        assert _copy().revoked_at is None, "the copy stays on, as it was"
        monkeypatch.setattr(consent_windows, "_said_at", {})
        account.knows_the_questions = True
        consent_windows.sync_account_always()
        assert len(account.said("/bind")) == 2 and _copy().account_bound is True

    def test_every_question_before_a_start_says_which_machine_it_is_aimed_at(self, home):
        account = home["account"]
        bridge_client.read_always_allow(OLD)
        bridge_client.read_the_account(file_sha256="ab" * 32, printer_name=OLD)
        bridge_client.record_start(authority_id=GRANT, kind="machine_always", file_sha256="ab" * 32, printer_name=OLD)
        asked = account.said("/may-i-print") + [b for _m, p, b in account.calls if p.endswith("/record-start")]
        assert len(asked) == 3 and all(body["machine_code"] == home["code"] for body in asked)
        bridge_client.read_always_allow("nobody-here")
        assert account.said("/may-i-print")[-1]["machine_code"] == "", "a name no machine answers to has no code"


class TestARenameTheAccountCarries:
    def test_always_allow_stays_on_under_the_new_name(self, home):
        account = home["account"]
        result = rename_printer(OLD, NEW)
        assert result["permissions"] == {"followed": ["w_timed", "w_always"], "closed": [], "carried": ["w_copy"]}
        copy = _copy()
        assert copy.revoked_at is None and copy.scope == (NEW,) and copy.machine == home["machine"]
        assert copy.account_grant == GRANT and copy.account_bound is True
        assert account.revoked == [] and account.grant["live"] is True and account.grant["printers"] == [NEW]
        assert account.said("/renamed") == [
            {"machine_code": home["code"], "old_name": OLD, "new_name": NEW, "seq": 0},
        ]
        assert account.said("/bind") == [{"machine_code": home["code"], "printer_name": OLD}], "told first, while it had the old name"
        assert f"Always allow, turned on from your Kiln account page, now names {NEW!r}." in result["message"]
        assert "turned off" not in result["message"]
        # It still answers for the same machine, asked of the account as at every start.
        assert consent_windows.account_confirms(copy, NEW) and not consent_windows.account_confirms(copy, OLD)
        assert consent_windows._always_stands(copy, NEW)

    def test_a_second_rename_carries_it_again(self, home):
        rename_printer(OLD, NEW)
        result = rename_printer(NEW, "garage-a1")
        assert result["permissions"]["carried"] == ["w_copy"] and _copy().scope == ("garage-a1",)
        assert home["account"].said("/renamed")[-1] == {
            "machine_code": home["code"], "old_name": NEW, "new_name": "garage-a1", "seq": 1,
        }


class TestARenameTheAccountDoesNotCarry:
    """Turned off and told, as before the account could carry anything."""

    def _closed_as_before(self, home: dict[str, Any], result: dict[str, Any]) -> None:
        assert result["permissions"]["closed"] == ["w_copy"] and "carried" not in result["permissions"]
        copy = _copy()
        assert copy.revoked_at is not None and copy.revoked_reason == consent_windows.REASON_PRINTER_RENAMED
        assert copy.scope == (OLD,)
        assert "turned off" in result["message"] and "now names" not in result["message"]
        assert home["account"].grant["printers"] == [OLD], "the account's record was not renamed"

    @pytest.mark.parametrize("why", ["not_bound", "name_taken", "stale", "delegation_revoked", "tier_required"])
    def test_a_refusal_closes_it_and_tells_the_account(self, home, why):
        home["account"].grant["machine_code"] = home["code"]
        home["account"].refuses = why
        result = rename_printer(OLD, NEW)
        self._closed_as_before(home, result)
        assert home["account"].revoked == ["printer_renamed"]

    def test_an_account_that_does_not_know_the_question_closes_it(self, home):
        home["account"].knows_the_questions = False
        result = rename_printer(OLD, NEW)
        self._closed_as_before(home, result)
        assert home["account"].revoked == ["printer_renamed"]

    def test_a_record_the_account_has_down_for_another_machine_is_not_asked_to_follow(self, home):
        home["account"].grant["machine_code"] = "id:" + "0" * 24
        result = rename_printer(OLD, NEW)
        self._closed_as_before(home, result)
        assert home["account"].said("/renamed") == []

    def test_a_copy_for_another_machine_is_not_asked_to_follow(self, home):
        windows = [w for w in consent_windows.all_windows() if w.id != "w_copy"]
        consent_windows._write([
            *windows,
            Window(id="w_copy", set_by="account:me", set_at=time.time(), until=None, scope=(OLD,), source=SOURCE_WEB,
                   always=True, machine="_printer:serial:zzz999", account_grant=GRANT),
        ])
        result = rename_printer(OLD, NEW)
        self._closed_as_before(home, result)
        assert home["account"].said("/renamed") == [] and home["account"].said("/bind") == []

    def test_the_answer_has_to_say_the_record_now_names_the_new_name(self, home, monkeypatch):
        """An answer that only says yes is not taken for a carry."""
        account = home["account"]
        real = account.request

        def _only_yes(method: str, url: str, **kw: Any) -> _Answer:
            if url.endswith("/renamed"):
                account.calls.append((method, url.removeprefix(NOWHERE), dict(kw.get("json") or {})))
                return _Answer(200, {"success": True, "delegation": {**account.grant, "machine_code": home["code"]}})
            return real(method, url, **kw)

        import requests

        monkeypatch.setattr(requests, "request", _only_yes)
        result = rename_printer(OLD, NEW)
        self._closed_as_before(home, result)


class TestACopyThatCannotBeWrittenAfterTheAccountCarried:
    def test_the_account_is_asked_to_carry_back_and_the_rename_is_undone_whole(self, home, monkeypatch):
        account = home["account"]
        real_write = consent_windows._write
        names_new = {"seen": False}

        def _write(windows: list[Window]) -> None:
            if any(w.id == "w_copy" and w.scope == (NEW,) for w in windows):
                names_new["seen"] = True
                raise OSError("disk full")
            real_write(windows)

        monkeypatch.setattr(consent_windows, "_write", _write)
        with pytest.raises(RenameRefused) as caught:
            rename_printer(OLD, NEW)
        assert names_new["seen"] and caught.value.code == "RENAME_FAILED"
        assert "Everything was put back" in caught.value.message
        assert [(b["old_name"], b["new_name"], b["seq"]) for b in account.said("/renamed")] == [(OLD, NEW, 0), (NEW, OLD, 1)]
        assert account.grant["printers"] == [OLD] and account.grant["live"] is True and account.revoked == []
        copy = _copy()
        assert copy.revoked_at is None and copy.scope == (OLD,)
        assert OLD in _saved(home["config"])["printers"] and NEW not in _saved(home["config"])["printers"]
        assert home["db"].rows_under_printer_name(OLD)["print_outcomes"] == 1
        assert account.records_moved == [(OLD, NEW), (NEW, OLD)]
