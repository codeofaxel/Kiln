"""Preview confirmation gate.

Product safety gate: ``start_print`` refuses to execute unless the
calling agent has demonstrated -- via a fresh confirmation token --
that a preview was rendered and the user approved it.

Without this gate an agent can slice, wrap, upload, and start a print
without ever showing the user a preview -- and a missing start-gcode or
an off-bed centering that a preview would catch by eye reaches the
printer as a nozzle crash.

Enforcement model (two-step):

    1. Agent calls ``render_preview_for_print(file_path, printer_id)``.
       This renders multi-angle previews (visualize_model), serializes
       them for display, and returns a token like ``pg_<hex>_<ttl>``.
       The user sees the preview in their chat and approves.

    2. Agent passes that token to ``start_print(confirmation_token=...)``.
       Server validates the token (matches file hash + printer, within
       TTL, not yet used).  If valid, start_print proceeds.  If not,
       start_print refuses with ``PREVIEW_NOT_CONFIRMED``.

Escape hatch: ``KILN_SKIP_PREVIEW_GATE=1`` environment variable bypasses
the gate for advanced users / CI.  Logged on every bypass.
"""
from __future__ import annotations

import hashlib
import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

# Token format: pg_<32 hex chars>.  10-minute TTL by default.
_TOKEN_PREFIX = "pg_"
_DEFAULT_TTL_SEC = 600


def _looks_like_path(s: str) -> bool:
    """Decide whether ``s`` is a filesystem path or a bare identifier.

    The old heuristic was ``"/" in s or "\\" in s or "." in s`` — the
    dot check was wrong because every slicer output filename has a dot
    (``coaster.3mf``, ``plate_1.gcode``).  That caused ``validate()``
    to try to hash ``"coaster.3mf"`` as a file path from the server's
    cwd; the file didn't exist there, ``hash_file()`` returned the
    sentinel ``"NO_FILE:..."``, and the token check rejected every
    real start_print with ``token_file_hash_mismatch``.

    A path must contain a directory separator.  A bare filename (even
    ``"coaster.3mf"``) has no separator and should NOT be treated as
    a path.  Absolute paths start with ``/`` on POSIX and ``C:\\``-
    style on Windows; relative paths always contain ``os.sep``.
    """
    return "/" in s or "\\" in s


@dataclass
class PreviewToken:
    token: str
    file_hash: str            # SHA-256 of the file bytes at issue time.
    filename_key: str         # basename(file_path) — the stable key
                              # start_print can match against, since it
                              # doesn't have access to the local bytes
                              # (the file lives on the printer).
    printer_id: str | None
    issued_at: float
    ttl_seconds: int
    #: Which door showed the person the file — "stage", "url" or "png" —
    #: and what the server had on record for it when the token was issued.
    #: Empty for a token minted by a caller that did not say (the CLI's
    #: fulfillment path, older callers); the print gate reads it for the
    #: audit line, never to decide.
    door: str = ""
    evidence: dict = field(default_factory=dict)
    #: The local file the preview was of, when the token was issued for a
    #: path.  Read only to find what a later start of the same file name
    #: was previewed as (:meth:`PreviewGate.previewed_source`).
    source_path: str = ""
    #: True while one start holds it (:meth:`PreviewGate.hold`).
    held: bool = False
    #: The plate that was shown, of a file that holds several, or of one only
    #: named here (:mod:`kiln.print_plate`).  ``None``: the file is one print.
    plate: int | None = None

    def expired(self, now: float | None = None) -> bool:
        if now is None:
            now = time.time()
        return (now - self.issued_at) > self.ttl_seconds


class PreviewGate:
    """Thread-safe registry of outstanding preview confirmation tokens.

    Validation strategy: a token carries BOTH a content hash (computed
    at issue time from the local bytes) and a filename key (basename
    of the file as the agent/user named it).  ``validate`` accepts
    either a local path (hash-compared) or a bare filename (key-
    compared).  A start by the printer-side name finds its token by the
    key; the token's hash then rides the clearance, and the bytes the
    printer would print are held to it before the start
    (:mod:`kiln.approved_bytes`).
    """

    def __init__(self) -> None:
        self._tokens: dict[str, PreviewToken] = {}
        self._lock = threading.Lock()

    def issue(
        self,
        file_path_or_hash: str,
        printer_id: str | None = None,
        ttl_seconds: int = _DEFAULT_TTL_SEC,
        *,
        door: str = "",
        evidence: dict | None = None,
        plate_number: int | None = None,
    ) -> PreviewToken:
        """Issue a new confirmation token for a file about to be printed.

        *plate_number* is the plate that was shown, for a file that holds
        several; with none said, the plate a start prints when it names none.

        *door* and *evidence* are what ``issue_preview_token`` verified
        before calling this; they ride the token so the print gate can say
        which door signed the print off.
        """
        from kiln.print_plate import FIRST_PLATE, plate_that_prints

        source_path = ""
        if _looks_like_path(file_path_or_hash):
            file_hash = hash_file(file_path_or_hash)
            filename_key = os.path.basename(file_path_or_hash)
            source_path = os.path.abspath(file_path_or_hash)
            plate = plate_that_prints(source_path, plate_number)
        else:
            plate = plate_number or FIRST_PLATE
            # Caller passed a bare filename or a pre-computed hash.
            # If it looks like a slicer output filename (common shape
            # ``something.3mf|.gcode|.gco|.stl``), treat the whole
            # thing as the filename_key and leave the hash empty —
            # the token will only be validatable by key match.
            if "." in file_path_or_hash and len(file_path_or_hash) < 256:
                filename_key = file_path_or_hash
                file_hash = ""
            else:
                filename_key = ""
                file_hash = file_path_or_hash
        token_str = _TOKEN_PREFIX + secrets.token_hex(16)
        t = PreviewToken(
            token=token_str,
            file_hash=file_hash,
            filename_key=filename_key,
            printer_id=printer_id,
            issued_at=time.time(),
            ttl_seconds=ttl_seconds,
            door=door,
            evidence=dict(evidence or {}),
            source_path=source_path,
            plate=plate,
        )
        with self._lock:
            self._tokens[token_str] = t
            # Garbage-collect expired tokens while we're here.
            now = time.time()
            self._tokens = {
                k: v for k, v in self._tokens.items() if v.held or not v.expired(now)
            }
        return t

    def validate(
        self,
        token_str: str,
        file_path_or_name: str,
        printer_id: str | None = None,
        consume: bool = True,
    ) -> tuple[bool, str | None]:
        """:meth:`validate_detail` without the token — the shape every
        existing caller reads."""
        ok, reason, _token = self.validate_detail(
            token_str, file_path_or_name, printer_id=printer_id, consume=consume,
        )
        return ok, reason

    def validate_detail(
        self,
        token_str: str,
        file_path_or_name: str,
        printer_id: str | None = None,
        consume: bool = True,
        *,
        held: bool = False,
        plate_number: int | None = None,
    ) -> tuple[bool, str | None, PreviewToken | None]:
        """Validate a confirmation token against a file + printer.

        Accepts either:
          * A full local path — matched by content hash (strongest).
          * A bare filename (no separators) — matched by filename_key.

        start_print calls this with the bare printer-side file_name,
        which has no separators, so the key path is the canonical
        match for the real-world hot path.  Tests + CLI tools that
        have a local path get the stronger hash check for free.

        Returns ``(ok, reason_if_not_ok, token)``.  On success with
        ``consume=True`` the token is removed (single-use).  The token
        rides back so the gate can read which door it was issued for.
        *held* says the caller is the start holding it (:meth:`hold`); to
        any other start a held token is in use.  *plate_number* is the plate
        the start prints (plate 1 when it names none): a token for another
        plate of the file does not cover it.
        """
        if not token_str or not token_str.startswith(_TOKEN_PREFIX):
            return False, "invalid_token_format", None
        with self._lock:
            t = self._tokens.get(token_str)
        if t is None:
            return False, "token_not_found_or_already_used", None
        if t.held and not held:
            return False, "token_in_use", t
        if t.expired() and not held:
            return False, "token_expired", t

        if _looks_like_path(file_path_or_name):
            # Caller has a local path — prefer content-hash match.
            if not t.file_hash:
                # Token was issued with a bare filename so we have no
                # hash to compare against; fall through to key match.
                if os.path.basename(file_path_or_name) != t.filename_key:
                    return False, "token_filename_mismatch", t
            else:
                actual_hash = hash_file(file_path_or_name)
                if t.file_hash != actual_hash:
                    return False, "token_file_hash_mismatch", t
        else:
            # Caller has a bare filename (e.g. the printer-side
            # file_name on start_print).  Match by filename_key; no
            # bogus hash_file() call on a non-path.
            if t.filename_key:
                if file_path_or_name != t.filename_key:
                    return False, "token_filename_mismatch", t
            elif t.file_hash:
                # Token was issued with a pre-computed hash (no path,
                # no filename) — fall through to hash string equality.
                if t.file_hash != file_path_or_name:
                    return False, "token_file_hash_mismatch", t
            else:
                # Neither side has a handle to match on.
                return False, "token_has_no_binding", t

        from kiln.print_plate import FIRST_PLATE

        if t.plate is not None and t.plate != (plate_number or FIRST_PLATE):
            return False, "token_plate_mismatch", t

        # Match by printer_id if token was scoped to one
        if t.printer_id and printer_id and t.printer_id != printer_id:
            return False, "token_printer_mismatch", t
        if consume:
            with self._lock:
                if self._tokens.pop(token_str, None) is None:
                    return False, "token_not_found_or_already_used", None
        return True, None, t

    def hold(
        self, token_str: str, file_path_or_name: str, printer_id: str | None = None,
        *, plate_number: int | None = None,
    ) -> tuple[bool, str | None, PreviewToken | None]:
        """:meth:`validate_detail`, holding the token for one start.  Until
        that start uses it (:meth:`spend`) or lets it go (:meth:`release`),
        no other start can."""
        ok, reason, t = self.validate_detail(
            token_str, file_path_or_name, printer_id=printer_id, consume=False, plate_number=plate_number,
        )
        if not ok or t is None:
            return ok, reason, t
        with self._lock:
            if self._tokens.get(token_str) is not t:
                return False, "token_not_found_or_already_used", None
            if t.held:
                return False, "token_in_use", t
            t.held = True
        return True, None, t

    def release(self, token_str: str) -> None:
        """Let a held token go, unused: good for the next start of the same
        print, within the time it always had."""
        with self._lock:
            t = self._tokens.get(token_str)
            if t is not None:
                t.held = False

    def spend(self, token_str: str) -> None:
        """Use a held token up."""
        with self._lock:
            self._tokens.pop(token_str, None)

    def previewed_source(self, token_str: str, file_name: str) -> str | None:
        """The local file a live token was issued for, when a start names
        that file only by its name on the printer: the path, or ``None``.

        Only for a token issued for a path whose base name is *file_name*'s
        and whose bytes still hash to what was previewed, so the file this
        returns is exactly the file the person was shown.  Never consumes
        the token and never raises."""
        if not token_str or not file_name:
            return None
        with self._lock:
            t = self._tokens.get(token_str)
        if t is None or t.expired() or not t.source_path or not t.file_hash:
            return None
        if os.path.basename(str(file_name)) != t.filename_key:
            return None
        try:
            if hash_file(t.source_path) != t.file_hash:
                return None
        except OSError:
            return None
        return t.source_path


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# What each refusal above means to a person, for every door that shows one.
_REASON_WORDS: dict[str, str] = {
    "invalid_token_format": "the preview token isn't one Kiln issued",
    "token_not_found_or_already_used": "Kiln has no record of the preview token, or it was already used",
    "token_expired": "the preview token has expired",
    "token_in_use": "another start is using the preview token right now",
    "token_filename_mismatch": "the preview token was issued for a different file",
    "token_file_hash_mismatch": "the file has changed since its preview was shown",
    "token_plate_mismatch": "the preview was of another plate of this file",
    "token_has_no_binding": "the preview token doesn't name a file",
    "token_printer_mismatch": "the preview token was issued for a different printer",
}


def reason_in_words(reason: str | None) -> str:
    """A refusal from :meth:`PreviewGate.validate_detail` as a clause a person can read."""
    return _REASON_WORDS.get(reason or "", "the preview token doesn't fit this print")


def hash_file(path: str) -> str:
    """SHA-256 hash of a file's contents (first 32 hex chars — short but
    collision-resistant enough for this use case).

    A ``.gltf`` keeps its shape in files beside it: those are hashed with it,
    so a changed one is a changed model."""
    p = Path(path)
    if not p.is_file():
        return f"NO_FILE:{path}"
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    if p.suffix.lower() == ".gltf":
        from kiln.untrusted_gltf import add_companions

        add_companions(h, p)
    return h.hexdigest()[:32]


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_gate: PreviewGate | None = None
_gate_lock = threading.Lock()


def get_preview_gate() -> PreviewGate:
    global _gate  # noqa: PLW0603
    if _gate is None:
        with _gate_lock:
            if _gate is None:
                _gate = PreviewGate()
    return _gate
