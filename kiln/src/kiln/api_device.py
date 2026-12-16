"""Stable per-machine id sent to the hosted Kiln API as the device fingerprint.

When this install talks to ``api.kiln3d.com`` with a *license-key* bearer
(the hosted-pro proxy in ``kiln.server._pro_api_call``, and terms-sync in
``kiln.terms``), it sends the ``X-Kiln-Device-Fingerprint`` header so the
server's per-license device-activation cap can count this machine.  A
license-bearer request that omits it is rejected once the cap is enforced.

This is deliberately a MIRROR of kiln-pro's ``kiln_pro.device_fingerprint``
resolver — same env var, same on-disk file, same value format — so that a
machine running both packages reports ONE device and never burns two of a
license's activations.  Public Kiln cannot import kiln-pro, hence the copy.

Distinct from two neighbors that look similar:
  * ``kiln.device.get_device_fingerprint`` — a one-way *hashed* hardware id
    for anonymous telemetry (different value, different purpose).
  * ``kiln.usage_ledger.device_id`` — a separate id at ``~/.kiln/device_id``
    for the JWT-only stats endpoint.
Neither is the activation-cap fingerprint; do not substitute them here.

:func:`client_headers` is the one place every request to Kiln's servers
names this Kiln's version.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Mapping
from pathlib import Path

#: Header every license-bearer API client must send.
DEVICE_FINGERPRINT_HEADER = "X-Kiln-Device-Fingerprint"

#: Env override (highest precedence) — lets an operator pin the id.
_ENV_VAR = "KILN_DEVICE_FINGERPRINT"


def _fingerprint_path() -> Path:
    return Path.home() / ".kiln" / "device_fingerprint"


def device_fingerprint() -> str:
    """Return a stable local device fingerprint (a persisted random UUID).

    Resolution order: ``KILN_DEVICE_FINGERPRINT`` env override → the value
    cached at ``~/.kiln/device_fingerprint`` → a freshly-minted id that is
    then persisted.  On any filesystem error this returns an ephemeral id
    rather than raising — a fingerprint is never worth failing a request
    over.
    """
    explicit = os.environ.get(_ENV_VAR, "").strip()
    if explicit:
        return explicit

    path = _fingerprint_path()
    try:
        if path.is_file():
            value = path.read_text(encoding="utf-8").strip()
            if value:
                return value
        path.parent.mkdir(parents=True, exist_ok=True)
        value = f"kiln-device-{uuid.uuid4().hex}"
        path.write_text(value, encoding="utf-8")
        if os.name != "nt":
            path.chmod(0o600)
        return value
    except Exception:
        return f"kiln-device-{uuid.uuid4().hex}"


def device_fingerprint_headers() -> dict[str, str]:
    """The one header every license-bearer API client merges into its request."""
    return {DEVICE_FINGERPRINT_HEADER: device_fingerprint()}


#: The header every request to Kiln's servers carries: the Kiln version
#: this process runs, so the servers answer in the shape this release reads.
CLIENT_VERSION_HEADER = "X-Kiln-Client-Version"


#: The AI app driving this Kiln, as one word from ``kiln.agent_host.APPS``,
#: on each request this computer makes to Kiln's servers with its own
#: sign-in.  Left off when no app is driving (a person's own terminal
#: command, a background service), when nobody is signed in here, on a
#: request that carries no sign-in, and on a request that goes straight to
#: the database with the shared key.  A label only,
#: for the account's own history, so it does not follow the sharing switch
#: the daily heartbeat follows.
AGENT_APP_HEADER = "X-Kiln-Agent-App"

#: The header a request straight to the database carries its shared key in.
_SHARED_KEY_HEADER = "apikey"
#: The header a request carries its sign-in in.
_SIGN_IN_HEADER = "authorization"


def _signed_in_here() -> bool:
    """Whether this computer holds an account sign-in, read from the
    sign-in file alone; never the network."""
    from kiln import auth_session

    return auth_session.stored_session_state() == "stored" or auth_session.holds_machine_credential()


def _agent_app(headers: Mapping[str, str]) -> str:
    """The connected app's word for a request carrying *headers*, once the
    outbound guard has passed it, or ``""``."""
    from kiln.agent_host import connected_app
    from kiln.outbound_guard import scrub

    said = connected_app()
    names = {str(name).lower() for name in headers}
    if not said or _SIGN_IN_HEADER not in names or _SHARED_KEY_HEADER in names:
        return ""
    if not _signed_in_here():
        return ""
    return str(scrub({"agent_app": said}).get("agent_app") or "")


def client_headers(headers: Mapping[str, str] | None = None) -> dict[str, str]:
    """*headers* (a new dict) with :data:`CLIENT_VERSION_HEADER` set to this
    Kiln's version and, when an AI app is driving this signed-in Kiln,
    :data:`AGENT_APP_HEADER` naming it.  Every request to Kiln's servers
    builds its headers here.  Never raises."""
    from kiln.version_check import _current_version

    out = dict(headers or {})
    try:
        out[CLIENT_VERSION_HEADER] = str(_current_version() or "unknown")
    except Exception:  # noqa: BLE001 -- a header is never worth failing a request over
        out[CLIENT_VERSION_HEADER] = "unknown"
    for name in [name for name in out if str(name).lower() == AGENT_APP_HEADER.lower()]:
        del out[name]
    try:
        app = _agent_app(out)
        if app:
            out[AGENT_APP_HEADER] = app
    except Exception:  # noqa: BLE001 -- a label is never worth failing a request over
        pass
    return out


#: Whether this install has a printer set up, on each request to Kiln's
#: servers that runs a served tool: :data:`PRINTERS_HERE_SOME` or
#: :data:`PRINTERS_HERE_NONE`.  Left off when it could not be read.  Only a
#: yes or no: no printer's name, kind or address goes with it.
PRINTERS_HERE_HEADER = "X-Kiln-Printers-Here"
PRINTERS_HERE_SOME = "some"
PRINTERS_HERE_NONE = "none"
