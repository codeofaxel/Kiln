"""This computer signed in to a Kiln account, and what the account is sent.

The sign-in is the file ``kiln signin`` writes, read by the real code; only
the network is stood in for, by an account that answers the way Kiln's
servers do.
"""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

PREFS = "/api/cloud/user/prefs"
PUSH = "/api/cloud/outcomes/push"


def token_of(account: str) -> str:
    """An access token for *account*, good for a day, as the sign-in file keeps it."""
    def part(body: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(body).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'none'})}.{part({'sub': account, 'exp': time.time() + 86400})}.sig"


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
    """The account's side of a push: every row sent to it, and its answer.

    ``takes`` says which rows it keeps.  One it does not is counted refused
    and named nowhere in the answer, as Kiln's servers do.
    """

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.takes: Callable[[dict[str, Any]], bool] = lambda _row: True
        self.keeps_prints_on = "account"

    def answer(self, _tool: str, _method: str, path: str, body: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
        if path == PREFS:
            return {"status": "success", "print_history": self.keeps_prints_on}
        rows = (body or {}).get("rows") or []
        assert path != PUSH or len(rows) <= 200
        self.rows.extend(rows)
        taken = [r["source_job_id"] for r in rows if self.takes(r)]
        return {"status": "success", "success": True, "kept": taken, "held": [], "refused": len(rows) - len(taken)}

    def sent(self) -> list[dict[str, Any]]:
        """What it was sent since this was last asked."""
        rows, self.rows = self.rows, []
        return rows


def here(monkeypatch: pytest.MonkeyPatch, folder: Path) -> tuple[Computer, Account]:
    """This computer, signed out, and an account that answers its pushes.

    Anything else a signed-in Kiln would ask of a server finds nobody there:
    each address is a port on this computer that nothing listens on."""
    import kiln.history_courier as history_courier

    monkeypatch.setenv("KILN_AUTH_HOME", str(folder))
    for address in ("KILN_API_URL", "KILN_CLOUD_API_URL"):
        monkeypatch.setenv(address, "http://127.0.0.1:9")
    monkeypatch.setenv("KILN_NO_UPDATE_CHECK", "1")
    account = Account()
    monkeypatch.setattr(history_courier, "_request", account.answer)
    return Computer(folder), account
