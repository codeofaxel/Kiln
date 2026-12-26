"""This computer signed in to a Kiln account, and what the account is sent.

The sign-in is the file ``kiln signin`` writes, read by the real code; only
the network is stood in for, by servers that answer the way Kiln's do and
know whose a request is the way they do: by the sign-in it carries.
"""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

PREFS = "/api/cloud/user/prefs"
PUSH = "/api/cloud/outcomes/push"
FORGET = "/api/cloud/outcomes/forget"
#: The question asked as a print starts, and a note taken back by itself.
QUESTION = "/api/cloud/outcomes/owed"
NOTE = "/api/cloud/outcomes/note"
#: The most rows, ids or designs the servers take in one call.
MOST = 200
#: A port on this computer that nothing listens on.
NOWHERE = "http://127.0.0.1:9"


def token_of(account: str) -> str:
    """An access token for *account*, good for a day, as the sign-in file keeps it."""
    def part(body: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(body).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'none'})}.{part({'sub': account, 'exp': time.time() + 86400})}.sig"


def account_of(headers: dict[str, str]) -> str:
    """The account a request is made as."""
    claims = headers["Authorization"].removeprefix("Bearer ").split(".")[1]
    return str(json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))["sub"])


class Computer:
    """Whose Kiln account this computer is signed in to."""

    def __init__(self, folder: Path) -> None:
        self._file = folder / ".kiln" / "auth_tokens.json"

    def sign_in(self, account: str) -> None:
        self._write({"access_token": token_of(account), "refresh_token": "rt"})

    def sign_out(self) -> None:
        self._file.unlink(missing_ok=True)

    def sign_in_runs_out(self) -> None:
        """Kiln's servers refused to renew it: it is still on this computer
        and is good for nothing until the person signs in again."""
        held = json.loads(self._file.read_text())
        self._write({**held, "refresh_token": "", "refresh_rejected_at": time.time()})

    def _write(self, held: dict[str, Any]) -> None:
        self._file.parent.mkdir(parents=True, exist_ok=True)
        self._file.write_text(json.dumps(held))


def names_a_version_or_a_start(row: dict[str, Any]) -> bool:
    """The rows servers that do not take every print yet do take."""
    return bool(row.get("version_id") or row.get("print_event_id"))


class Account:
    """The servers' side of a push: every row sent, whose it was sent as,
    their answer, and what each account is left holding.

    ``takes`` says which rows they keep.  One they do not is counted refused
    and named nowhere in the answer, as Kiln's servers do.
    """

    def __init__(self) -> None:
        #: Each row sent, with the account it was sent as.
        self.rows: list[tuple[str, dict[str, Any]]] = []
        self.takes: Callable[[dict[str, Any]], bool] = lambda _row: True
        #: Where each account keeps its print history: on the account, unless
        #: said here to be on the ``computer``.
        self.keeps_prints_on: dict[str, str] = {}
        #: The accounts that was asked of, in order.
        self.asked: list[str] = []
        #: Each call to forget prints: the account it was made as, the
        #: prints' ids and the designs.
        self.forgets: list[tuple[str, list[str], list[str]]] = []
        #: Whether such a call gets through.
        self.answers_forgets = True
        #: The prints each account holds, by their ids, and the note on each.
        self.holds: dict[str, dict[str, str | None]] = {}
        #: Each question asked as a print started: as whom, and the version.
        self.questions: list[tuple[str, str]] = []
        #: Each note taken back by itself: as whom, and the print's id.
        self.notes: list[tuple[str, str]] = []
        #: Told of each request, ``(path, whose, what)``: as it reaches the
        #: servers and before they act on it, and once they have.
        self.as_it_arrives: list[Callable[[str, str, Any], None]] = []
        self.once_it_is_done: list[Callable[[str, str, Any], None]] = []

    def answer(self, _method: str, url: str, *, headers: dict[str, str], json: Any = None, **_kw: Any) -> httpx.Response:
        path = url.removeprefix(NOWHERE)
        if path not in (PREFS, PUSH, FORGET, QUESTION, NOTE) or (path == FORGET and not self.answers_forgets):
            raise httpx.ConnectError("nobody is there")
        whose = account_of(headers)
        for told in list(self.as_it_arrives):
            told(path, whose, json)
        answered = self._act(path, whose, json)
        for told in list(self.once_it_is_done):
            told(path, whose, json)
        return answered

    def _act(self, path: str, whose: str, json: Any) -> httpx.Response:
        held = self.holds.setdefault(whose, {})
        if path == QUESTION:
            self.questions.append((whose, json["version_id"]))
            return httpx.Response(200, json={"status": "success", "success": True})
        if path == NOTE:
            assert json["clear"] is True and set(json) == {"job_id", "clear"}
            self.notes.append((whose, json["job_id"]))
            if json["job_id"] not in held:
                return httpx.Response(404, json={
                    "status": "error", "success": False, "code": "PRINT_NOT_FOUND", "error": "Not on your account.",
                })
            held[json["job_id"]] = None
            return httpx.Response(200, json={"status": "success", "success": True, "note_cleared": True})
        if path == FORGET:
            ids, designs = json["ids"], json["design_ids"]
            if max(len(ids), len(designs)) > MOST:
                return httpx.Response(400, json={
                    "status": "error", "success": False, "code": "INVALID_INPUT", "error": f"At most {MOST} a call.",
                })
            self.forgets.append((whose, ids, designs))
            assert len(self.forgets) < 100, "asked without end"
            for forgotten in ids:
                held.pop(forgotten, None)
            # The count is of prints of kept versions alone, so it says
            # nothing about the others.
            return httpx.Response(200, json={"status": "success", "success": True, "forgotten": 0})
        if path == PREFS:
            self.asked.append(whose)
            return httpx.Response(200, json={
                "status": "success", "print_history": self.keeps_prints_on.get(whose, "account"),
            })
        rows = json["rows"]
        assert len(rows) <= MOST
        self.rows.extend((whose, row) for row in rows)
        taken = [r["source_job_id"] for r in rows if self.takes(r)]
        for row in rows:
            if row["source_job_id"] in taken:
                note = None if row.get("note_clear") else row.get("note") or held.get(row["source_job_id"])
                held[row["source_job_id"]] = note
        return httpx.Response(200, json={
            "status": "success", "success": True, "kept": taken, "held": [], "refused": len(rows) - len(taken),
        })

    def sent_as(self) -> list[str]:
        """The accounts the rows since :meth:`sent` was last asked were sent as."""
        return [whose for whose, _row in self.rows]

    def sent(self) -> list[dict[str, Any]]:
        """What was sent since this was last asked."""
        rows, self.rows = self.rows, []
        return [row for _whose, row in rows]


def _signed_out(monkeypatch: pytest.MonkeyPatch, folder: Path) -> Computer:
    monkeypatch.setenv("KILN_AUTH_HOME", str(folder))
    monkeypatch.setattr("kiln.sharing_consent.store_path", lambda: folder / ".kiln" / "sharing.json")
    for address in ("KILN_API_URL", "KILN_CLOUD_API_URL"):
        monkeypatch.setenv(address, NOWHERE)
    monkeypatch.setenv("KILN_NO_UPDATE_CHECK", "1")
    return Computer(folder)


def signed_in(monkeypatch: pytest.MonkeyPatch, folder: Path, who: str = "me") -> Computer:
    """This computer, signed in to *who*'s account the way ``kiln signin``
    leaves it, for a test that answers for the servers itself.  A print made
    from now on is *who*'s (:mod:`kiln.print_accounts`)."""
    computer = _signed_out(monkeypatch, folder)
    computer.sign_in(who)
    return computer


def owed_here(db: Any) -> list[dict[str, Any]]:
    """The rows the account this computer is signed in to has coming."""
    from kiln.auth_session import account_code_on_file

    return db.outcomes_owed_to_account(account=account_code_on_file())


def here(monkeypatch: pytest.MonkeyPatch, folder: Path) -> tuple[Computer, Account]:
    """This computer, signed out and remembering nothing of any account, and
    the servers that answer its pushes.  Anything else a signed-in Kiln would
    ask of them finds nobody there."""
    computer = _signed_out(monkeypatch, folder)
    account = Account()
    monkeypatch.setattr(httpx, "request", account.answer)
    return computer, account
