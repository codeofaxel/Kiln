"""Carries this computer's design history to Kiln's servers and back.

The design-history tools (branch, merge, cherry-pick, the history views)
run on Kiln's servers.  On a computer without kiln-pro each one is a stub
that forwards the call; this module is what the stub adds for them:

* before the call, the records of every design the call names
  (:mod:`kiln.history_vault`) ride in the body as ``history_records``;
* after it, the ``history_delta`` the server answers with is written back
  into those records and into the design library, and the answer says the
  history was kept on this computer.

The server keeps none of it.  Which tools take part, and how, is the
``history`` block of each tool's entry in ``pro_tool_manifest.json``:
``served`` for the tools above, or the name of a cloud door this module
runs itself (``push``, ``pull``, ``clone``, ``remote_branches``), against
Kiln's cloud routes with the person's own sign-in.  Pushing is how history
leaves this computer: when the person asks, or after each save when they
turned automatic saving on in their Kiln account (Kiln Pro).

**A design locked to this computer is never saved to the account.**  Every
door that would save one there (a push, an automatic push, a release push,
a pull request) asks :func:`lock_refusal` first and is refused in plain
words.  The served history calls still run: the design passes through Kiln's
servers for the length of the call and is not kept there.

**Two computers, one branch.**  When the account's branch moved on another
computer, a push keeps this computer's versions in the account as a branch
of their own, ``<branch>@<computer>``, and says how to merge it.  Nothing is
ever merged automatically.

A push sends each model once: it asks the account which models it already
keeps (``POST /api/cloud/meshes/stored``), sends the missing ones as their
own bytes, one a request (``PUT /api/cloud/meshes/<sha256>``), and pushes
the history naming each version's model by ``mesh_sha256``.  A server that
does not know the question gets the models inside the push instead.

A pull or a clone brings each model once the same way: it asks for an
answer naming each version's model, fetches each one this computer does not
keep, one a request (``GET /api/cloud/meshes/<sha256>``), checks each against
the fingerprint it asked for, and only then records the history.  A server
that answers with the models inside (one that predates this) is read as
before, and so is the answer asked for again when a model cannot come on
its own.

**The notes beside each model** (the layer a relief was designed in, a
carve's faces: :func:`kiln.history_vault.note_suffixes`) travel with it, and
only the new or changed ones cross.  The "which models do you keep" question
asks for them too (``"notes": true``); an account that keeps notes answers
with the fingerprint (SHA-256) of each note it keeps beside each model.  A
push carries a model's notes the account lacks or keeps differently once,
inside the recipe of the newest version naming the model
(``mesh_notes_b64``: ``{suffix: base64}``), up to half of
:data:`CLOUD_REQUEST_LIMIT`; the rest wait for a later push.  A pull or clone
asks the same question of the models it brought and fetches each note this
computer does not already keep beside the model naming the same bytes, one a
request (``GET /api/cloud/meshes/<sha256>/notes/<name>``, the name being the
suffix without its dots and ``.json``).  A note is kept only when it names
its model's bytes.  A server whose answer lists no notes, or that has no
"which models do you keep" door, is sent none and asked for none.  A note
never fails a push or a pull: one that cannot be sent or fetched is left
behind and logged.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import math
import os
import stat
import time
import uuid
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

from kiln import plain_words as _plain_words
from kiln.cli_command import kiln_command
from kiln.served_answer import read_refusal

if TYPE_CHECKING:
    from kiln.auth_session import ApiBearer

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
#: The most designs one call sends, matching what the server takes.
_MAX_DESIGNS = 4
#: The mesh bytes one call carries, across every design it sends; base64 and
#: the records around them stay under the 24 MiB the server reads for a
#: history call.
_MESH_BUDGET = 16 * 1024 * 1024
_WAIT_S = 120.0
#: The most fingerprints one "which models do you keep?" request names,
#: matching what the server takes.
_MAX_FINGERPRINTS_ASKED = 1000
#: How much of a model file is read at a time while it is fingerprinted.
_HASH_CHUNK = 1024 * 1024
#: The field a pull or clone asks with to have its models named rather than
#: carried, and the value; Kiln's answer carries the same pair when it did.
_MESH_TRANSPORT = "mesh_transport"
_BY_FINGERPRINT = "by_sha256"
#: The field of a push's request that says whose id this Kiln keeps a branch
#: under, and the answer it gives: the account's.
_BRANCH_IDS = "branch_ids"
_ACCOUNTS = "account"
#: The code of the account's refusal of a push whose branch name another
#: live branch of the design has there.
_NAME_TAKEN = "BRANCH_NAME_TAKEN"
#: The longest wait on the API's request rate one model's fetch sits out
#: (seconds), and how many times it waits for the same model.  A longer wait
#: is an allowance for the day: said, never sat out.
_RATE_WAIT_MAX_S = 120
_RATE_WAITS_PER_MODEL = 5
#: The most one request to Kiln's cloud routes may carry, as Kiln's servers
#: read it.  The notes one push carries stay under half of it.
CLOUD_REQUEST_LIMIT = 128 * 1024 * 1024
#: The field the "which models do you keep" question asks for each model's
#: notes with, and the field the answer lists them in.
_MODEL_NOTES = "notes"

#: How the "which models do you keep" question asks for the largest model the
#: account keeps, and where the answer states it: ``{"max_bytes": ...,
#: "keeps_record": True}``.  The limit is the account's to state; this
#: computer holds no copy of it.
_MODEL_LIMIT = "model_limit"

#: How a push names a version whose model stays on this computer because it
#: is past that limit: ``{"sha256": ..., "bytes": ...}`` on the version, and
#: no model named.  The account keeps the version's record without the file.
_STAYS_HERE = "model_stays_here"

#: The account's note, inside a version's recipe, on a version it keeps
#: without its model: ``{"sha256", "bytes", "limit_bytes"}``.
_NOT_KEPT = "model_not_kept"

_DESIGN_KEYS = ("design_id",)
_ARTIFACT_KEY = "artifact_id"
_ARTIFACT_TYPE_KEY = "artifact_type"


def _ids(value: Any) -> list[str]:
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    if isinstance(value, (list, tuple)):
        return [v.strip() for v in value if isinstance(v, str) and v.strip()]
    return []


def _about_designs(arguments: dict[str, Any]) -> bool:
    kind = (arguments or {}).get(_ARTIFACT_TYPE_KEY)
    return kind is None or str(kind).strip().lower() in ("", "design")


def designs_for_call(vault: Any, arguments: dict[str, Any]) -> tuple[list[str], set[str]]:
    """The designs a call names, and the versions it names, by argument name.

    The same rule Kiln's server reads a call by: a ``design_id`` (or an
    ``artifact_id`` of a design), and anything ending in ``branch_id`` /
    ``version_id`` / ``release_id``, looked up in this computer's records.
    """
    from kiln.held_versions import design_of

    designs: list[str] = []
    versions: set[str] = set()
    if not _about_designs(arguments):
        return designs, versions

    def add(design_id: Any) -> None:
        if isinstance(design_id, str) and design_id and design_id not in designs:
            designs.append(design_id)

    for key, value in (arguments or {}).items():
        name = str(key)
        singular = name[:-1] if name.endswith("_ids") else name
        if singular in _DESIGN_KEYS or singular.endswith("_design_id") or singular == _ARTIFACT_KEY:
            for design_id in _ids(value):
                add(design_id)
        elif singular.endswith("branch_id"):
            for branch_id in _ids(value):
                add(vault.design_of_branch(branch_id))
        elif singular.endswith("version_id"):
            for version_id in _ids(value):
                versions.add(version_id)
                # A version of a design these records have not taken in yet:
                # naming its design is what brings it in.
                add(vault.design_of_version(version_id) or design_of(version_id))
        elif singular == "release_id":
            for release_id in _ids(value):
                add(vault.design_of_release(release_id))
    return designs, versions


#: The most saved features or presets one call sends (a listing sends all).
_MAX_LIBRARY_ITEMS = 200


def library_items_for_call(vault: Any, kind: str, arguments: dict[str, Any], tool: str = "") -> list[str]:
    """The features or presets a call is about, by argument name.

    The item's own id, anything ending in ``version_id`` / ``branch_id``, or a
    ``release_id``, looked up in this computer's records.  A listing that
    names none is about every one this computer keeps.
    """
    from kiln.history_vault import LIBRARY_KINDS

    keys = LIBRARY_KINDS[kind]
    found: list[str] = []

    def add(item_id: Any) -> None:
        if isinstance(item_id, str) and item_id and item_id not in found:
            found.append(item_id)

    for key, value in (arguments or {}).items():
        name = str(key)
        singular = name[:-1] if name.endswith("_ids") else name
        if singular == keys["id"]:
            for item_id in _ids(value):
                add(item_id)
        elif singular.endswith("version_id"):
            for vid in _ids(value):
                add(vault.library_item_of(kind, "version", vid))
        elif singular.endswith("branch_id"):
            for bid in _ids(value):
                add(vault.library_item_of(kind, "branch", bid))
        elif singular == "release_id":
            for rid in _ids(value):
                add(vault.library_item_of(kind, "release", rid))
    if not found and tool.startswith("list_"):
        found = vault.library_items(kind)
    return found[:_MAX_LIBRARY_ITEMS]


def records_for_call(
    arguments: dict[str, Any], vault: Any = None, *, kinds: tuple[str, ...] = ("designs",), tool: str = "",
    file_param: str = "", file_limits: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The ``history_records`` a served history call sends.

    *kinds* is the manifest's say of which records the tool works on: design
    history (the default), ``features`` or ``presets``.  ``file_bytes`` sends
    the files *file_param* names whole, within *file_limits* (the manifest's
    say of what Kiln's servers take; without it nothing is sent).
    """
    from kiln.history_vault import LIBRARY_KINDS, HistoryVault

    own = vault is None
    vault = vault or HistoryVault()
    try:
        out: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "designs": [], "named": []}
        if "designs" in kinds:
            designs, versions = designs_for_call(vault, arguments)
            left = _MESH_BUDGET
            for design_id in designs[:_MAX_DESIGNS]:
                vault.sync_from_library(design_id)
                if vault.has_design(design_id):
                    bundle = vault.bundle(design_id, meshes_for=versions, mesh_budget=left)
                    left -= sum(
                        len(s["recipe_dict"].get("mesh_bytes_b64") or "") * 3 // 4
                        for s in bundle["provenance_sidecars"]
                    )
                    out["designs"].append(bundle)
            out["named"] = designs[:_MAX_DESIGNS]
        for kind in kinds:
            if kind not in LIBRARY_KINDS:
                continue
            budget = [8 * 1024 * 1024]
            items = library_items_for_call(vault, kind, arguments, tool)
            out[kind] = [vault.library_bundle(kind, i, budget=budget) for i in items if vault.has_library_item(kind, i)]
            out[f"named_{kind}"] = items
        if "reflog" in kinds or "bisect" in kinds:
            _add_log_rows(vault, out, arguments, tool)
            if tool in _LOG_SAVES:
                out["reflog"] = [
                    e for e in out["reflog"]
                    if not (e.get("artifact_type") == "design" and vault.is_locked(str(e.get("artifact_id") or "")))
                ]
        if "files" in kinds and file_param:
            out["files"] = files_for_call(tool, arguments.get(file_param))
        if "file_bytes" in kinds and file_param and file_limits:
            out["file_bytes"] = file_bytes_for_call(arguments.get(file_param), file_limits)
        if "proven" in kinds:
            out["proven"] = vault.proven_recipes()
        return out
    finally:
        if own:
            vault.close()


#: The most log entries one call sends, matching what the server takes.
_MAX_LOG_ENTRIES = 2000
#: Which library kind a log entry's ``artifact_type`` names.
_LOG_KINDS = {"feature": "features", "preset": "presets"}


def _add_log_rows(vault: Any, out: dict[str, Any], arguments: dict[str, Any], tool: str) -> None:
    """Add the log entries and bisect sessions a history-log or bisect call reads.

    With them goes the one design, feature or preset a head move or a new
    search is about: an undo needs the branch it moves, a search the versions
    it walks.  A listing sends every entry or every open search; a call about
    one entry or one search sends that one.
    """
    artifact: tuple[str, str] | None = None
    reflog: list[dict[str, Any]] = []
    sessions: list[dict[str, Any]] = []
    reflog_id = str(arguments.get("reflog_id") or "")
    if tool in ("show_reflog", "get_reflog_entry", "push_reflog_to_cloud"):
        reflog = vault.log_entries(limit=_MAX_LOG_ENTRIES)
    elif tool == "restore_from_reflog_entry":
        entry = vault.log_entry(reflog_id) if reflog_id else None
        reflog = [entry] if entry else []
        if entry:
            artifact = (entry["artifact_type"], entry["artifact_id"])
    elif tool == "undo_last_head_change":
        branch_id = str(arguments.get("branch_id") or "")
        reflog = vault.log_entries(branch_id=branch_id, limit=50) if branch_id else []
        if reflog:
            artifact = (reflog[0]["artifact_type"], reflog[0]["artifact_id"])
    elif tool == "bisect_start":
        if isinstance(arguments.get("artifact_type"), str) and isinstance(arguments.get("artifact_id"), str):
            artifact = (arguments["artifact_type"], arguments["artifact_id"])
    elif tool == "list_bisect_sessions":
        sessions = vault.bisect_sessions(active_only=True)
    else:   # a call about one search
        session = vault.bisect_session(str(arguments.get("session_id") or ""))
        sessions = [session] if session else []
    out["reflog"] = reflog
    out["bisect"] = sessions
    if artifact is None:
        return
    kind, item_id = artifact
    if kind == "design":
        vault.sync_from_library(item_id)
        if vault.has_design(item_id) and not any(b.get("design_id") == item_id for b in out["designs"]):
            out["designs"].append(vault.bundle(item_id, meshes_for=set(), mesh_budget=_MESH_BUDGET))
        out["named"] = list(dict.fromkeys([*out.get("named", []), item_id]))
    elif kind in _LOG_KINDS:
        library = _LOG_KINDS[kind]
        if vault.has_library_item(library, item_id):
            out[library] = [vault.library_bundle(library, item_id, budget=[8 * 1024 * 1024])]
        out[f"named_{library}"] = [item_id]


#: The most recipe files one call sends (a start and fifty ancestors), and the
#: largest one read.
_MAX_FILES = 51
_MAX_FILE_BYTES = 256 * 1024
#: The model files whose recipe sits beside them in their folder.
_MODEL_SUFFIXES = (".stl", ".3mf")


def _is_recipe_name(name: str) -> bool:
    """A recipe (``.kiln_recipe.json``, ``.kiln_recipe.v3.json``) or a sidecar (``part.kiln.json``)."""
    return (
        name == ".kiln_recipe.json"
        or (name.startswith(".kiln_recipe.") and name.endswith(".json"))
        or (name.endswith(".kiln.json") and len(name) > len(".kiln.json"))
    )


def _json_file(path: Path) -> dict[str, Any] | None:
    """A recipe or sidecar file's record, or ``None``.

    Only a regular file named as one (never a link, never any other file):
    a pointer inside a recipe is the recipe's say, and what it names leaves
    this computer with the call.
    """
    try:
        if not _is_recipe_name(path.name) or path.is_symlink():
            return None
        if not path.is_file() or path.stat().st_size > _MAX_FILE_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def files_for_call(tool: str, value: Any) -> dict[str, Any]:
    """This computer's own recipe files a provenance reader opens, to send with it.

    The ancestry reader opens a recipe and every ``parent_version`` it names;
    the sidecar reader, the recipe in a model's folder and the ``.kiln.json``
    beside it, or the recipe it is given.  Kiln's servers open nothing of
    this computer's: they read copies of these.
    """
    arg = value if isinstance(value, str) else ""
    items: list[dict[str, Any]] = []
    if not arg:
        return {"arg": arg, "items": items}
    start = Path(arg).expanduser()
    if tool == "read_design_sidecar":
        candidates = (
            [start.parent / ".kiln_recipe.json", start.with_suffix(".kiln.json")]
            if start.suffix.lower() in _MODEL_SUFFIXES else [start]
        )
        for path in candidates:
            record = _json_file(path)
            if record is not None:
                items.append({"path": str(path), "record": record})
        return {"arg": arg, "items": items}
    seen: set[str] = set()
    current: Any = str(start)
    while isinstance(current, str) and current and current not in seen and len(items) < _MAX_FILES:
        seen.add(current)
        record = _json_file(Path(current))
        if record is None:
            break
        items.append({"path": current, "record": record})
        current = record.get("parent_version")
    return {"arg": str(start), "items": items}


#: What a file sent whole may be: a PDF (named ``.pdf``, and starting with
#: ``%PDF-`` after at most a byte-order mark and a little whitespace) or a 3MF
#: (named ``.3mf``, and a ZIP holding a 3MF's own parts).  The tools that take
#: one check a manual, so no other file of this computer's is read past its
#: opening bytes, whatever path an agent names, and a link is never followed
#: to whatever it points at.
_PDF_MAGIC = b"%PDF-"
_ZIP_MAGIC = b"PK\x03\x04"
_BOM = b"\xef\xbb\xbf"
_PDF_LEAD_BYTES = 16
_HEAD_BYTES = 64
_3MF_PARTS = ("[Content_Types].xml", "3D/3dmodel.model")
_OPEN_NO_LINK = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)


def _limit(limits: dict[str, Any], key: str) -> int:
    value = limits.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _starts_as_pdf(head: bytes) -> bool:
    if head.startswith(_BOM):
        head = head[len(_BOM):]
    lead = len(head) - len(head.lstrip(b" \t\r\n\f"))
    return lead <= _PDF_LEAD_BYTES and head[lead:].startswith(_PDF_MAGIC)


def _holds_3mf_parts(fh: Any) -> bool:
    """Whether the open file is a ZIP carrying a 3MF's own parts, read from
    its directory alone, through the untrusted-archive guard."""
    from kiln.untrusted_zip import UntrustedZipFile

    try:
        with UntrustedZipFile(fh) as archive:
            names = set(archive.namelist())
    except (zipfile.BadZipFile, ValueError, OSError):
        return False
    return all(part in names for part in _3MF_PARTS)


def _manual_bytes(path: Path, max_file: int) -> tuple[bytes | None, str | None]:
    """The bytes of the manual at *path*, or ``(None, why it is not sent)``.

    The named file itself must be a regular file, never a link (folders on
    the way are followed: a Mac's ``/tmp`` is one), and it is opened without
    following one, so a link put in its place after the look is not read.
    """
    kind = path.suffix.lower()
    if kind not in (".pdf", ".3mf"):
        return None, "not_a_manual"
    try:
        named = os.lstat(path)
    except OSError:
        return None, "not_found"
    if stat.S_ISLNK(named.st_mode):
        return None, "a_link"
    if not stat.S_ISREG(named.st_mode):
        return None, "not_found"
    if named.st_size > max_file:
        return None, "too_large"
    try:
        fd = os.open(path, _OPEN_NO_LINK)
    except OSError:
        return None, "unreadable"
    try:
        with os.fdopen(fd, "rb") as fh:
            opened = os.fstat(fh.fileno())
            if (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino):
                return None, "unreadable"   # swapped between the look and the open
            head = fh.read(_HEAD_BYTES)
            if kind == ".pdf":
                is_manual = _starts_as_pdf(head)
            else:
                is_manual = head.startswith(_ZIP_MAGIC) and _holds_3mf_parts(fh)
            if not is_manual:
                return None, "not_a_manual"
            fh.seek(0)
            data = fh.read(max_file + 1)
    except OSError:
        return None, "unreadable"
    if len(data) > max_file:
        return None, "too_large"
    return data, None


def file_bytes_for_call(value: Any, limits: dict[str, Any]) -> dict[str, Any]:
    """The files a call names (one path, or a list of them), to send whole.

    Each named file becomes an item: its path and the SHA-256 of its bytes,
    or why it was not sent (``not_found``, ``unreadable``, ``too_large``,
    ``not_a_manual``, ``a_link``, ``invalid``).  Each distinct file goes once,
    in ``contents_b64`` keyed by that SHA-256, so a run of identical copies
    costs one file.  Only a PDF or a 3MF, by its name AND its content, is read
    past its opening bytes (:func:`_manual_bytes`).  *limits* are what Kiln's
    servers take (``max_files``, ``max_file_bytes``, ``max_total_bytes``);
    past the first or the last, ``refused`` says why and nothing is sent.
    """
    max_files = _limit(limits, "max_files")
    max_file = _limit(limits, "max_file_bytes")
    max_total = _limit(limits, "max_total_bytes")
    named = value if isinstance(value, list) else [value]
    out: dict[str, Any] = {"arg": value, "items": [], "contents_b64": {}}
    if not (max_files and max_file and max_total):
        out["refused"] = "This install can't tell how much Kiln's servers take. Update Kiln and try again."
        out["refused_code"] = "UPDATE_KILN"
        return out
    if len(named) > max_files:
        out["refused"] = f"That is {len(named)} files; one call checks at most {max_files}. Check them in smaller batches."
        return out
    total = 0
    for raw in named:
        if not isinstance(raw, str) or not raw.strip():
            out["items"].append({"path": str(raw) if raw else "", "missing": "invalid"})
            continue
        item: dict[str, Any] = {"path": raw}
        out["items"].append(item)
        data, missing = _manual_bytes(Path(raw).expanduser(), max_file)
        if data is None:
            item["missing"] = missing
            continue
        digest = hashlib.sha256(data).hexdigest()
        item["sha256"] = digest
        if digest in out["contents_b64"]:
            continue
        total += len(data)
        if total > max_total:
            return {
                "arg": value, "items": [], "contents_b64": {},
                "refused": (
                    f"These files come to more than {max_total // (1024 * 1024)} MB together, more "
                    "than one call carries to Kiln's servers. Check them in smaller batches."
                ),
            }
        out["contents_b64"][digest] = base64.b64encode(data).decode("ascii")
    return out


#: How an answer names a file this computer sent (``kiln-file:<n>``, or
#: ``kiln-file:arg`` for the one the call named).
_FILE_MARK = "kiln-file:"


def _own_paths(value: Any, files: dict[str, Any]) -> Any:
    """*value* with each sent file named by this computer's own path again."""
    if isinstance(value, dict):
        return {k: _own_paths(v, files) for k, v in value.items()}
    if isinstance(value, list):
        return [_own_paths(v, files) for v in value]
    if isinstance(value, str) and value.startswith(_FILE_MARK):
        key = value[len(_FILE_MARK):]
        if key == "arg":
            return files.get("arg") or value
        items = files.get("items") or []
        if key.isdigit() and int(key) < len(items):
            return items[int(key)]["path"]
    return value


#: The tools whose new branch this computer's saves continue, as
#: ``create_design_branch`` describes ("Subsequent saves on this design flow
#: to the new branch").
_CHECKS_OUT = frozenset({"create_design_branch"})


def take_delta(
    answer: Any, sent: dict[str, Any] | None = None, vault: Any = None, *, tool: str = "",
) -> Any:
    """Write a served call's ``history_delta`` into this computer's records.

    Only the designs the call was about (*sent*, what :func:`records_for_call`
    returned) are written: an answer naming any other design changes nothing
    here.  A branch made by *tool* ``create_design_branch`` is checked out, so
    the next version saved here continues it.

    Each branch the answer moved or made is then saved to the person's Kiln
    account when they turned automatic saving on (:func:`_after_change`),
    through the same :func:`push` as ``kiln cloud push``; the answer says
    what became of it under ``auto_push``.
    """
    for key in ("files", "file_bytes"):
        if isinstance(answer, dict) and isinstance((sent or {}).get(key), dict):
            answer = _own_paths(answer, sent[key])
    if not isinstance(answer, dict) or not isinstance(answer.get("history_delta"), dict):
        return answer
    from kiln.history_vault import HistoryVault

    delta = answer.pop("history_delta")
    sent = sent or {}
    about = set(sent.get("named") or []) | {
        b.get("design_id") for b in sent.get("designs") or [] if isinstance(b, dict)
    }
    deltas = [
        d for d in delta.get("designs") or []
        if isinstance(d, dict) and d.get("design_id") in about
    ]
    own = vault is None
    vault = vault or HistoryVault()
    after: dict[str, Any] = {}
    try:
        heads_before = {
            str(d["design_id"]): _heads(vault, str(d["design_id"])) for d in deltas if d.get("design_id")
        }
        summaries = [vault.apply_delta(d) for d in deltas]
        library = _take_library_deltas(vault, delta, sent)
        log = vault.apply_log_delta(delta)
        # A recipe is filed only beside a design this call was about: one it
        # named, or one whose recipes it sent.  An answer naming any other
        # design's recipe file changes nothing here.
        recipes_of = about | {
            r.get("design_id") for r in sent.get("proven") or [] if isinstance(r, dict)
        }
        proven = vault.keep_proven_recipes([
            r for r in delta.get("proven") or []
            if isinstance(r, dict) and r.get("design_id") in recipes_of
        ])
        if proven:
            log = {**log, "proven_recipes": proven}
        continues = None
        made = answer.get("branch") if isinstance(answer.get("branch"), dict) else {}
        if tool in _CHECKS_OUT and made.get("branch_id") and summaries:
            branch = vault.check_out(str(made.get("design_id") or summaries[0]["design_id"]), made["branch_id"])
            continues = branch.get("name") if branch else None
        changed, made_one = _changed_branches(vault, heads_before)
        try:
            after = _after_change(changed, offer_due=made_one, vault=vault)
        except Exception:  # noqa: BLE001 -- saving to the account never undoes what was kept here
            logger.warning("history: the automatic push after %s failed", tool or "a call", exc_info=True)
    finally:
        if own:
            vault.close()
    if summaries or library or any(log.values()):
        kept: dict[str, Any] = {"where": "on this computer"}
        if summaries:
            kept["designs"] = [s["design_id"] for s in summaries]
        for key, count in log.items():
            if count:
                kept[key] = count
        for kind in ("features", "presets"):
            items = [s["item_id"] for s in library if s["kind"] == kind]
            if items:
                kept[kind] = items
        changed_here = [b for s in summaries + library for b in s["branches_changed_here"]]
        if changed_here:
            kept["not_moved"] = changed_here
            kept["note"] = (
                "A branch changed on this computer while Kiln's servers were "
                "working, so that branch was left as it is here. Run the call "
                "again to work from it as it is now."
            )
        if continues:
            kept["saves_continue"] = continues
        answer["history_kept"] = kept
    answer.update(after)
    return answer


def _heads(vault: Any, design_id: str) -> dict[str, Any]:
    return {b["branch_id"]: b.get("head_version_id") for b in vault.branches(design_id)}


def _changed_branches(vault: Any, heads_before: dict[str, dict[str, Any]]) -> tuple[dict[str, list[str]], bool]:
    """Each design's branches whose head moved since *heads_before*, and
    whether one of them is new."""
    changed: dict[str, list[str]] = {}
    made = False
    for design_id, before in heads_before.items():
        for b in vault.branches(design_id):
            if b.get("status") == "retired" or not b.get("head_version_id"):
                continue
            new = b["branch_id"] not in before
            made = made or new
            if new or before[b["branch_id"]] != b["head_version_id"]:
                changed.setdefault(design_id, []).append(b["branch_id"])
    return changed, made


def _take_library_deltas(vault: Any, delta: dict[str, Any], sent: dict[str, Any]) -> list[dict[str, Any]]:
    """Keep each feature or preset a call changed: one it named, or a new one.

    An item this computer already keeps and the call did not name is left as
    it is, whatever the answer says about it.
    """
    from kiln.history_vault import LIBRARY_KINDS

    out = []
    for kind, keys in LIBRARY_KINDS.items():
        named = set(sent.get(f"named_{kind}") or [])
        for d in delta.get(kind) or []:
            if not isinstance(d, dict):
                continue
            item_id = d.get(keys["id"])
            if not isinstance(item_id, str) or not item_id:
                continue
            if item_id not in named and vault.has_library_item(kind, item_id):
                continue
            summary = vault.apply_library_delta(kind, d)
            if summary is not None:
                out.append(summary)
    return out


def call_account(tool: str, **kwargs: Any) -> dict[str, Any]:
    """Call a tool that works on the person's Kiln account alone.

    Pull requests live in the account, shared with the design's team, so a
    review, a listing or a read sends nothing of this computer's history.
    """
    from kiln.server import _pro_api_call

    return _pro_api_call(tool, **kwargs)


def call_served(tool: str, *, kinds: tuple[str, ...] = ("designs",), **kwargs: Any) -> dict[str, Any]:
    """Call a served history tool with this computer's records, and keep the change.

    The command line's way in; the MCP stubs do the same around their own
    transport (``kiln.server._register_pro_tool_stubs``).
    """
    from kiln.server import _pro_api_call

    records = records_for_call(kwargs, kinds=kinds, tool=tool)
    refused = served_refusal(tool, records)
    if refused is not None:
        return refused
    return take_delta(_pro_api_call(tool, **kwargs, history_records=records), records, tool=tool)


# ---------------------------------------------------------------------------
# The cloud doors this computer runs itself
# ---------------------------------------------------------------------------


def _request(
    tool: str, method: str, path: str, body: dict[str, Any] | None = None, *,
    timeout: float | None = None, content: bytes | None = None, raw: bool = False, bearer: ApiBearer | None = None,
) -> dict[str, Any]:
    """Call one of Kiln's cloud routes as the signed-in person.

    *body* goes as JSON; *content*, when given, goes instead as the file's
    own bytes (``application/octet-stream``).  With *raw*, a success comes
    back as ``{"content": <the answer's own bytes>}``.  With *bearer*, the
    call is made as that sign-in whoever has signed in since; without it, as
    the one this computer holds now.
    """
    import httpx

    from kiln.auth_session import _api_base, resolve_api_bearer
    from kiln.served_answer import envelope_for_http, envelope_for_transport

    resolved = bearer if bearer is not None else resolve_api_bearer()
    if not resolved.token:
        from kiln.tiers_and_terms import signed_out_message, signin_hint_fields

        if resolved.state == "needs_signin":
            # A session that can no longer be renewed: a returning owner,
            # told to sign back in, never offered an account.
            return {
                "status": "error",
                "success": False,
                "error": str(resolved.detail or "") or "Your Kiln session has expired. Sign back in to continue.",
                "code": "KILN_SESSION_EXPIRED",
                "tool": tool,
                "why": "signed_out",
                **signin_hint_fields(),
            }
        from kiln.signin_offer import FIELD, history_offer

        said = signed_out_message()
        block = history_offer(tool)
        refusal = {
            "status": "error",
            "success": False,
            "error": f"{block['message']} {said}" if block is not None else said,
            "code": "KILN_ACCOUNT_NOT_PAIRED",
            "tool": tool,
            "why": "signed_out",
            **signin_hint_fields(),
        }
        if block is not None:
            refusal[FIELD] = block
        return refusal
    from kiln.api_device import client_headers

    headers = client_headers({"Authorization": f"Bearer {resolved.token}"})
    sent: dict[str, Any] = {"json": body}
    if content is not None:
        sent = {"content": content}
        headers["Content-Type"] = "application/octet-stream"
    try:
        resp = httpx.request(
            method, f"{_api_base()}{path}", headers=headers, timeout=timeout or _WAIT_S, **sent,
        )
    except Exception as exc:  # noqa: BLE001
        return envelope_for_transport(tool, exc, host=_api_base(), kind="sync")
    if raw and resp.status_code < 400:
        return {"content": resp.content}
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        data = None
    if resp.status_code >= 400:
        # A route's own refusal can be as bare as {"error": "..."}: it is an
        # error whatever its keys, or "not found" reads as an empty success.
        answer = dict(envelope_for_http(tool, resp.status_code, data, kind="sync"))
        answer.setdefault("status", "error")
        answer["success"] = False
        answer.setdefault("code", "NOT_FOUND" if resp.status_code == 404 else "KILN_API_HTTP_ERROR")
        answer.setdefault("tool", tool)
        answer.setdefault("http_status", resp.status_code)
        if resp.status_code == 429 and str(resp.headers.get("Retry-After") or "").isdigit():
            answer.setdefault("retry_after", int(resp.headers["Retry-After"]))
        return answer
    if isinstance(data, list):
        return {"items": data}
    return data if isinstance(data, dict) else {}


def _quote(value: str) -> str:
    from urllib.parse import quote

    return quote(value, safe="")


def _refused(tool: str, code: str, error: str) -> dict[str, Any]:
    return {"status": "error", "success": False, "code": code, "error": error, "tool": tool}


@contextlib.contextmanager
def _opened(vault: Any = None) -> Iterator[Any]:
    """*vault*, or this computer's records opened for the block and closed after."""
    if vault is not None:
        yield vault
        return
    from kiln.history_vault import HistoryVault

    own = HistoryVault()
    try:
        yield own
    finally:
        own.close()


# ---------------------------------------------------------------------------
# A design locked to this computer
# ---------------------------------------------------------------------------

LOCKED_CODE = "DESIGN_LOCKED"


def _design_name(design_id: Any) -> str | None:
    """The name of the design folder *design_id* resolves to, or ``None``.

    A push sends *design_id* to the account as the design's name, so it must
    BE that name: ``./mug`` reaches the folder ``mug`` and would be a second
    design there, and the lock judges the folder, not the spelling.
    """
    from kiln.history_vault import _design_folder

    folder = _design_folder(design_id)
    return None if folder is None else folder.name


def lock_refusal(
    tool: str, design_ids: Any, *, vault: Any = None, doing: str = "save it to your Kiln account",
) -> dict[str, Any] | None:
    """The refusal for saving any of *design_ids* to the person's Kiln account
    when one is locked to this computer, or ``None``.

    The one check every door that saves a design to the account makes.
    """
    ids = [d for d in dict.fromkeys(_ids(design_ids)) if d]
    with _opened(vault) as v:
        locked = [d for d in ids if v.is_locked(d)]
    if not locked:
        return None
    design_id = locked[0]
    return {
        **_refused(
            tool, LOCKED_CODE,
            f"{design_id} is locked to this computer, so Kiln did not {doing}. It is kept on "
            f"this computer; to change that, unlock it first with "
            f"`{kiln_command('design unlock', design_id)}`.",
        ),
        "design_id": design_id,
        "locked_designs": locked,
        "unlock": {
            "command": kiln_command("design unlock", design_id),
            "tool": "lock_design",
            "arguments": {"design_id": design_id, "locked": False},
        },
    }


def locked_design_label(design_id: Any, kind: str = "features", *, vault: Any = None) -> str | None:
    """What to say when a feature or preset is saved for a design locked here, or ``None``.

    A feature or preset carries its own files, never the design's; the one
    thing of the design it would send is the design's name, as a label.  A
    locked design's name stays on this computer, and the feature or preset
    is still saved.
    """
    if not isinstance(design_id, str) or not design_id:
        return None
    with _opened(vault) as v:
        if not v.is_locked(design_id):
            return None
    noun = "preset" if kind == "presets" else "feature"
    return (
        f"{design_id} is locked to this computer, so its name was left off this {noun}. "
        f"The {noun} itself was saved to your Kiln account."
    )


def without_locked_designs(
    design_id: Any, payload: dict[str, Any], kind: str = "features", *, vault: Any = None,
) -> tuple[Any, dict[str, Any], str | None]:
    """A feature or preset push with every design locked here taken out of it.

    The label (*design_id*) and the ``design_id`` on the branch and each
    version record are all names of a design; a locked one stays on this
    computer.  Returns ``(design_id, payload, said)``: the label or ``None``,
    the payload with locked names cleared, and the sentence for the answer
    (``None`` when nothing was locked).
    """
    rows = [payload.get("branch")] + list(payload.get("versions") or [])
    names = [design_id] + [r.get("design_id") for r in rows if isinstance(r, dict)]
    locked = []
    for name in dict.fromkeys(n for n in names if isinstance(n, str) and n):
        if locked_design_label(name, kind, vault=vault):
            locked.append(name)
    if not locked:
        return design_id, payload, None

    def _clear(row: Any) -> Any:
        if isinstance(row, dict) and row.get("design_id") in locked:
            return {**row, "design_id": None}
        return row

    cleared = {
        **payload,
        "branch": _clear(payload.get("branch")),
        "versions": [_clear(v) for v in payload.get("versions") or []],
    }
    return (None if design_id in locked else design_id), cleared, locked_design_label(locked[0], kind, vault=vault)


#: Served tools whose call keeps something of a design in the person's Kiln
#: account, and what the refusal says Kiln did not do.
_KEEPS_IN_ACCOUNT = {"propose_design_change": "open a pull request for it in your Kiln account"}
#: Served tools that save this computer's history log to the account: a
#: locked design's entries stay here.
_LOG_SAVES = frozenset({"push_reflog_to_cloud"})


def served_refusal(tool: str, sent: dict[str, Any] | None, *, vault: Any = None) -> dict[str, Any] | None:
    """The refusal for a served call that would keep a locked design in the
    account, or whose files are more than one call carries."""
    sending = (sent or {}).get("file_bytes")
    if isinstance(sending, dict) and sending.get("refused"):
        return _refused(tool, str(sending.get("refused_code") or "FILES_TOO_LARGE"), str(sending["refused"]))
    if tool not in _KEEPS_IN_ACCOUNT:
        return None
    return lock_refusal(tool, (sent or {}).get("named") or [], vault=vault, doing=_KEEPS_IN_ACCOUNT[tool])


def set_lock(design_id: str, locked: bool = True, *, vault: Any = None) -> dict[str, Any]:
    """Lock *design_id* to this computer, or unlock it, and say what that means."""
    from kiln.history_vault import _design_folder

    tool = "lock_design"
    if _design_folder(design_id) is None:
        return _refused(tool, "INVALID_INPUT", f"design_id must be a simple name, not a path: {design_id!r}")
    with _opened(vault) as v:
        now = v.set_locked(design_id, bool(locked))
    if now:
        said = (
            f"{design_id} is locked to this computer: Kiln will not save it to your Kiln account "
            "(no push, automatic save, release push or pull request) until you unlock it. "
            "Branching, merging and the history views still work; when Kiln's servers run one of "
            "those, the design passes through them for that call only and is not kept there. "
            "Anything of it already in your Kiln account stays there."
        )
    else:
        said = (
            f"{design_id} is unlocked: Kiln saves it to your Kiln account when you push it, "
            "or after each save when automatic saving is on."
        )
    return {"status": "success", "ok": True, "design_id": design_id, "locked": now, "said": said}


#: The most proven recipes one push sends (Kiln's servers keep no more per push).
_MAX_RECIPES_SENT = 500


def _send_recipes(tool: str, design_id: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Send *design_id*'s proven recipes to the account; what became of them."""
    sent = rows[:_MAX_RECIPES_SENT]
    answer = _request(tool, "POST", f"/api/cloud/designs/{_quote(design_id)}/proven/push", {"recipes": sent})
    if answer.get("status") == "error":
        return {
            "sent": 0,
            "error": read_refusal(answer).words("Kiln's servers did not keep them."),
            "code": answer.get("code"),
            "note": "The branch is in your Kiln account; its proven recipes are not, so run the push again later.",
        }
    out: dict[str, Any] = {"sent": len(sent), "kept": answer.get("kept", 0)}
    if len(rows) > len(sent):
        out["left_out"] = len(rows) - len(sent)
    return out


def _bring_recipes(tool: str, design_id: str, vault: Any) -> dict[str, Any]:
    """Bring the account's proven recipes for *design_id* beside it here."""
    answer = _request(tool, "GET", f"/api/cloud/designs/{_quote(design_id)}/proven")
    if answer.get("status") == "error":
        return {
            "error": read_refusal(answer).words("Kiln's servers did not answer."),
            "code": answer.get("code"),
            "note": "The design is here; its proven recipes are not, so pull again later.",
        }
    rows = answer.get("recipes") if isinstance(answer.get("recipes"), list) else []
    return {"in_account": len(rows), "files_changed": vault.merge_proven_rows(design_id, rows)}


def push(
    tool: str, design_id: str, branch_id: str | None = None, *, make_room_for: str | None = None,
    vault: Any = None, _names_settled: bool = False,
) -> dict[str, Any]:
    """Send one branch of this computer's history, and the design's proven
    recipes, to the person's Kiln account.

    Refused here, sending nothing, when the design is locked to this
    computer.  When the account's branch moved on another computer, this
    computer's versions are kept there as a branch of their own instead
    (:func:`_keep_as_this_computers`).  *make_room_for* is the person's
    answer when their plan's designs are full (``FREE_SLOT_IN_USE``): the
    design in their account to archive so this one fits.  Kiln's servers
    archive it, never delete it, and only when this push is kept.
    """
    from kiln.history_vault import HistoryVault

    own = vault is None
    vault = vault or HistoryVault()
    try:
        folder = _design_name(design_id)
        if folder != design_id:
            return _refused(
                tool, "INVALID_INPUT",
                f"design_id must be the design's own name, not a path to it: {design_id!r}"
                + (f" is the design {folder!r}." if folder else "."),
            )
        locked = lock_refusal(tool, [design_id], vault=vault)
        if locked is not None:
            return locked
        recipes = vault.proven_rows(design_id)
        vault.sync_from_library(design_id)
        if branch_id:
            branch = vault.branch(branch_id)
        else:
            # The main this computer's saves continue, when it holds more
            # than one branch of that name.
            saving = vault.checked_out(design_id)
            branch = saving if (saving or {}).get("name") == "main" else vault.branch_named(design_id, "main")
        if branch is None or branch.get("design_id") != design_id:
            return _refused(tool, "BRANCH_NOT_FOUND", f"No branch {branch_id or 'main'} of {design_id} on this computer.")
        members = vault.memberships(branch["branch_id"])
        held_here = vault.version_ids(design_id)
        versions, sidecars = [], []
        meshes: dict[str, Path] = {}
        # Models in the design's folder that this computer's history does
        # not keep (each is larger than it keeps): never sent, and said.
        left_out: dict[str, Path] = {}
        from kiln.history_vault import _design_folder, library_mesh_not_kept

        for m in members:
            v = vault.version(m["version_id"])
            if v is None:
                continue
            recipe = dict(v["recipe"])
            mesh = vault.mesh_path(v.get("mesh_sha256"))
            if mesh is not None:
                meshes[v["version_id"]] = mesh
                recipe["stl_path"] = mesh.name
            elif (big := library_mesh_not_kept(_design_folder(design_id), recipe.get("stl_path"))) is not None:
                left_out[v["version_id"]] = big
            versions.append({
                "version_id": v["version_id"],
                "parent_version_id": v["parent_version_id"],
                "created_at": v["created_at"],
            })
            sidecars.append({"version_id": v["version_id"], "recipe_dict": recipe})
    finally:
        if own:
            vault.close()
    from kiln import design_tie
    from kiln.history_vault import _without_local_paths

    body = {
        "branch": branch,
        "versions": versions,
        "memberships": members,
        "provenance_sidecars": _without_local_paths(sidecars),
        # The design this folder is synced with, or its history when it is
        # synced with none: Kiln's servers refuse a push into another design,
        # or into one sharing no version with it, before they keep anything.
        **design_tie.push_fields(_design_folder(design_id), held_here, design_id=design_id),
        # This Kiln keeps a branch under the id the account gives it.
        _BRANCH_IDS: _ACCOUNTS,
    }
    if make_room_for:
        body["make_room_for"] = make_room_for
    refused, listed, stayed = _send_models(tool, body, meshes, design_id=design_id, left_out=left_out)
    if refused is not None:
        return refused
    _carry_notes(body, meshes, listed)
    answer = _request(tool, "POST", f"/api/cloud/designs/{_quote(design_id)}/branches/push", body)
    if answer.get("http_status") == design_tie.REFUSED_STATUS and _judged_push(body):
        # Nothing was kept there and nothing changes here.
        return _push_refusal(tool, design_id, body, answer)
    if answer.get("code") == _NAME_TAKEN and not _names_settled:
        # The account keeps another branch under this name.  When that
        # branch is one this computer has since renamed or retired, the
        # account hears of that first, and the push is sent once more.
        told = _tell_of_rename(
            tool, design_id, branch, answer.get("held_by"), answer.get("held_head"), None if own else vault,
        )
        if told:
            return push(
                tool, design_id, branch["branch_id"], make_room_for=make_room_for,
                vault=None if own else vault, _names_settled=True,
            )
    if _diverged(answer) or _name_taken(answer):
        # The account's branch moved on, or another branch there holds this
        # name: either way this computer's work is kept as a copy of its own.
        out = _keep_as_this_computers(
            tool, design_id, branch, body, answer, vault=None if own else vault, taken=_name_taken(answer),
        )
        if out.get("status") == "error":
            return out
    elif answer.get("status") == "error":
        return answer
    else:
        kept_as = _branch_kept_as(design_id, branch["branch_id"], answer, None if own else vault)
        out = {"status": "success", "push": answer, "design_id": design_id, "branch_id": kept_as}
        if answer.get("behind"):
            # The account's branch is ahead of this computer's: nothing was
            # sent, and the answer never reads as a save.
            pull = kiln_command("cloud pull", design_id)
            out["behind"] = True
            out["said"] = (
                f"Nothing was sent: {branch.get('name') or 'main'} of {design_id} in your Kiln account is "
                f"ahead of this computer's. Run `{pull}` to bring it here."
            )
        made_room = answer.get("made_room") if isinstance(answer, dict) else None
        if isinstance(made_room, dict) and made_room.get("note"):
            # Which of their designs was archived to make room, said at the
            # top of the answer so an agent tells the person what moved.
            out["made_room"] = made_room
    if stayed and not out.get("behind"):
        # Said once: which version went as a record, its size, the limit,
        # and where its model is.
        out["models_stayed_here"] = _said_models_stayed(body, stayed)
        out["said_models"] = " ".join(out["models_stayed_here"])
        offers = _slim_offers(stayed)
        if offers:
            # The account's offer of a slimmer copy, said once; a model too
            # detailed to slim there is told the way out, and offered nothing.
            callable_offers = [o for o in offers if not o.get("withheld")]
            if callable_offers:
                out["slim_offers"] = callable_offers
            for sentence in dict.fromkeys(o["said"] for o in offers):
                out["said_models"] += " " + sentence
    # The numbers the account gave the versions it now holds, taken here;
    # the proven recipes are read after, so each goes to the account under
    # its version's number there.
    from kiln.version_numbers import NumbersNotTaken

    with _opened(None if own else vault) as v:
        try:
            numbers = v.take_account_numbers(design_id, out.get("push"))
        except NumbersNotTaken as exc:
            # The push stands: the versions are in the account.  The numbers
            # wait for the next push or pull, and the person is told.
            numbers = {"error": "not taken on this computer this time", "said": str(exc)}
        if recipes:
            recipes = v.proven_rows(design_id)
    if numbers:
        out["numbers_here"] = numbers
        if numbers.get("said"):
            out["said_numbers"] = numbers["said"]
    # The account kept the push: a folder synced with no design is tied to
    # this one from now on.
    tie = design_tie.keep(design_tie.judge(
        design_id, _design_folder(design_id), out.get("push"), doing="push",
        here=[row["version_id"] for row in versions], tool=tool,
    ))
    if tie:
        out["tie"] = tie
        if tie.get("said"):
            out["said_tie"] = tie["said"]
    if recipes:
        out["proven_recipes"] = _send_recipes(tool, design_id, recipes)
    return out


def _tell_of_rename(
    tool: str, design_id: str, pushed: dict[str, Any], held_by: Any, held_head: Any, vault: Any,
) -> bool:
    """Tell the account that the branch it keeps under the pushed branch's
    name has been renamed or retired on this computer; whether it took that.

    Only the branch's name and whether it is retired are sent, on the head
    the account already holds: none of its versions here are pushed.  A
    branch this computer does not have, or has under that same live name,
    is another branch, and nothing is sent.
    """
    if not isinstance(held_by, str) or not held_by or held_by == pushed.get("branch_id"):
        return False
    with _opened(vault) as v:
        other = v.branch(held_by)
    if other is None or other.get("design_id") != design_id or other.get("branch_id") != held_by:
        return False
    if other.get("name") == pushed.get("name") and other.get("status") != "retired":
        return False
    answer = _request(
        tool, "POST", f"/api/cloud/designs/{_quote(design_id)}/branches/push",
        {"branch": {**other, "head_version_id": held_head}, "versions": [], "memberships": [],
         "provenance_sidecars": [], _BRANCH_IDS: _ACCOUNTS},
    )
    return answer.get("status") != "error"


def _branch_kept_as(design_id: str, sent_id: str, answer: dict[str, Any], vault: Any) -> str:
    """The id the account keeps the pushed branch under; when it is not the
    id sent, the branch here is kept under it from now on."""
    kept = answer.get("branch_id")
    if not isinstance(kept, str) or not kept or kept == sent_id:
        return sent_id
    with _opened(vault) as v:
        return kept if v.take_account_branch_id(design_id, sent_id, kept) else sent_id


def _judged_push(body: dict[str, Any]) -> bool:
    """Whether a push's request carries what Kiln's servers judge its design by."""
    from kiln import design_tie

    return any(k in body for k in (design_tie.KEY_FIELD, design_tie.LINE_FIELD, design_tie.HISTORY_FIELD))


def _push_refusal(tool: str, design_id: str, body: dict[str, Any], answer: dict[str, Any]) -> dict[str, Any]:
    """A push Kiln's servers refused for its design, in public Kiln's words:
    the code the server named, else what the request carried says which."""
    from kiln import design_tie

    code = answer.get("code")
    if code not in (design_tie.REFUSED_CODE, design_tie.UNRELATED_CODE):
        tied = design_tie.KEY_FIELD in body or design_tie.LINE_FIELD in body
        code = design_tie.REFUSED_CODE if tied else design_tie.UNRELATED_CODE
    return design_tie.refusal(design_id, "push", tool=tool, code=code)


def _diverged(answer: dict[str, Any]) -> bool:
    """Whether a push was refused because the account's branch moved on."""
    if answer.get("status") != "error":
        return False
    return answer.get("code") == "BRANCH_DIVERGED" or (
        answer.get("http_status") == 409 and answer.get("error") == "branch diverged"
    )


def _name_taken(answer: dict[str, Any]) -> bool:
    """Whether a push was refused because another branch of the design, in
    the account, holds the pushed branch's name."""
    return answer.get("status") == "error" and answer.get("code") == _NAME_TAKEN


def _plan_refusal(answer: dict[str, Any]) -> bool:
    """Whether a refusal is the person's plan not including what was asked."""
    code = str(answer.get("code") or "")
    return (
        answer.get("http_status") == 402 or code == "PRO_REQUIRED" or code.startswith("FREE_")
        or bool(answer.get("required_tier"))
    )


def _own_branch_id(branch_id: str, computer: str) -> str:
    """The id of this computer's own copy of *branch_id*: the same every push."""
    return uuid.uuid5(uuid.NAMESPACE_URL, f"kiln-history-computer:{branch_id}:{computer}").hex


def _keep_as_this_computers(
    tool: str, design_id: str, branch: dict[str, Any], body: dict[str, Any], refused: dict[str, Any],
    *, vault: Any = None, taken: bool = False,
) -> dict[str, Any]:
    """Keep this computer's versions of a branch the account moved on, as
    ``<branch>@<computer>``: a branch of their own, the moved one untouched.
    With *taken*, the account holds another branch under this name (made
    elsewhere), and the copy is kept the same way; that branch is untouched.

    A refusal of the plan's (a design the plan does not keep) leaves the
    server's own answer (*refused*) as it was; nothing is recorded here
    unless the account kept the branch.  Never merges, and never makes room:
    this design is already in the account.
    """
    with _opened(vault) as v:
        computer = v.computer_name()
        name = str(branch.get("name") or "main")
        if name.endswith(f"@{computer}"):
            return refused
        own_name = f"{name}@{computer}"
        # The copy this computer already keeps under that name, by whichever
        # id it is kept under; else a new one.
        before = v.branch_named(design_id, own_name) or {}
        own_id = before.get("branch_id") or _own_branch_id(branch["branch_id"], computer)
    own = {
        **branch,
        "branch_id": own_id,
        "name": own_name,
        "parent_branch_id": branch["branch_id"],
        "created_at": before.get("created_at") or time.time(),
        "status": "active",
    }
    members = [{**m, "branch_id": own_id} for m in body.get("memberships") or []]
    sent = {k: val for k, val in body.items() if k != "make_room_for"}
    answer = _request(
        tool, "POST", f"/api/cloud/designs/{_quote(design_id)}/branches/push",
        {**sent, "branch": own, "memberships": members},
    )
    if answer.get("status") == "error":
        if _plan_refusal(answer):
            return refused
        return {**refused, "kept_as_refused": {"code": answer.get("code"), "error": read_refusal(answer).words()}}
    kept_id = answer.get("branch_id")
    if isinstance(kept_id, str) and kept_id and kept_id != own_id:
        # The account keeps this computer's copy under an id of its own.
        own, own_id = {**own, "branch_id": kept_id}, kept_id
        members = [{**m, "branch_id": kept_id} for m in members]
    with _opened(vault) as v:
        v.keep_branch_copy(own, members)
    if taken:
        return {
            "status": "success",
            "push": answer,
            "design_id": design_id,
            "branch_id": own_id,
            "kept_as": own_name,
            "name_taken": {
                "branch": name,
                "branch_id": branch["branch_id"],
                "held_by": refused.get("held_by"),
            },
            "said": (
                f"Your Kiln account already keeps another branch named {name} in {design_id}, made "
                f"elsewhere, so Kiln kept this computer's work there as {own_name} and replaced nothing. "
                f"Nothing was merged."
            ),
        }
    pull_cmd = kiln_command("cloud pull", design_id, *(() if name == "main" else ("--branch", name)))
    check = kiln_command("merge check", design_id, own_name, name)
    run = kiln_command("merge run", design_id, own_name, name)
    return {
        "status": "success",
        "push": answer,
        "design_id": design_id,
        "branch_id": own_id,
        "kept_as": own_name,
        "diverged": {
            "branch": name,
            "branch_id": branch["branch_id"],
            "account_head": refused.get("remote_head"),
        },
        "merge": {"pull": pull_cmd, "check": check, "run": run},
        "said": (
            f"The {name} branch of {design_id} in your Kiln account moved on another computer, so "
            f"Kiln kept this computer's work there as {own_name} and replaced nothing. Nothing was "
            f"merged. To bring them together, run `{pull_cmd}`, then `{check}` and `{run}`."
        ),
    }


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(_HASH_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _carry_models(body: dict[str, Any], meshes: dict[str, Path]) -> None:
    """Put each model inside the push, for a server that predates sending them once."""
    for sidecar in body["provenance_sidecars"]:
        mesh = meshes.get(sidecar["version_id"])
        if mesh is not None:
            sidecar["recipe_dict"]["mesh_bytes_b64"] = base64.b64encode(mesh.read_bytes()).decode("ascii")


def _send_models(
    tool: str, body: dict[str, Any], meshes: dict[str, Path], *, design_id: str = "",
    left_out: dict[str, Path] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, dict[str, str]] | None, dict[str, dict[str, Any]]]:
    """Put each model a push uses in the person's account once, by fingerprint.

    Asks which of them the account keeps, sends only the missing ones, one a
    request, and names each version's model by ``mesh_sha256`` in *body*;
    Kiln's server refuses a push naming a model the account does not keep.
    A server that does not know the question gets the models inside *body*
    instead, as pushes always carried them.  The question carries the
    folder's tie when *body* does, so a folder synced with a different
    design is refused before any model is sent (:mod:`kiln.design_tie`).

    A model past the largest the account keeps (the account says how large,
    in its answer) is not sent: its version goes as a record without the
    model (:data:`_STAYS_HERE`), and the rest of the branch goes as usual.
    So does a version whose model is in the design's folder and not in this
    computer's history (*left_out*), when the account states its limit.

    Returns ``(refusal, listed, stayed)``: *refusal* is ``None`` when the
    push may go, or the answer to give when a model was not kept (nothing is
    pushed then).  *listed* is the account's notes, ``{sha256: {suffix:
    fingerprint}}``, or ``None`` when any answer listed none (or the models
    went inside *body*): then no note is carried.  *stayed* is ``{version_id:
    {"bytes", "limit_bytes", "path", "offer"}}`` for each version sent
    without its model: its size, the limit, where its file is, and the
    account's offer of a slimmer copy when its answer made one.
    """
    shas: dict[str, str] = {}
    for version_id, mesh in meshes.items():
        try:
            shas[version_id] = _file_sha256(mesh)
        except OSError as exc:
            return _refused(
                tool, "MODEL_UNREADABLE",
                f"Kiln could not read the model of version {version_id} on this computer "
                f"({_plain_words.said(exc)}), so nothing was pushed.",
            ), None, {}
    from kiln import design_tie

    wanted = sorted(set(shas.values()))
    kept: set[str] = set()
    listed: dict[str, dict[str, str]] | None = {}
    limit = 0
    offer: dict[str, str] = {}
    # Asked even with no model to send, when one was left out of this
    # computer's history: the answer states the account's limit.
    asks = range(0, max(len(wanted), 1 if left_out else 0), _MAX_FINGERPRINTS_ASKED)
    tied = (
        {"design_id": design_id, **{k: body[k] for k in (design_tie.KEY_FIELD, design_tie.LINE_FIELD, design_tie.HISTORY_FIELD) if k in body}}
        if design_id and _judged_push(body) else {}
    )
    for start in asks:
        answer = _request(
            tool, "POST", "/api/cloud/meshes/stored",
            {"sha256s": wanted[start:start + _MAX_FINGERPRINTS_ASKED], _MODEL_NOTES: True, _MODEL_LIMIT: True, **tied},
        )
        if tied and answer.get("http_status") == design_tie.REFUSED_STATUS:
            return _push_refusal(tool, design_id, body, answer), None, {}
        if answer.get("status") == "error" and answer.get("http_status") not in (404, 405):
            return answer, None, {}
        stored = answer.get("stored")
        if not isinstance(stored, list):
            _carry_models(body, meshes)
            return None, None, {}
        kept |= {s for s in stored if isinstance(s, str)}
        batch = _notes_listed(answer)
        listed = None if batch is None or listed is None else {**listed, **batch}
        limit = _model_limit(answer) or limit
        offer = _slim_offer(answer) or offer
    stayed: dict[str, dict[str, Any]] = {}
    for version_id, sha in shas.items():
        if sha in kept:
            continue
        if limit:
            try:
                size = meshes[version_id].stat().st_size
            except OSError:
                size = 0
            if size > limit:
                stayed[version_id] = {"bytes": size, "limit_bytes": limit, "path": str(meshes[version_id]), "offer": offer}
                continue
        answer = _request(tool, "PUT", f"/api/cloud/meshes/{sha}", content=meshes[version_id].read_bytes())
        if answer.get("status") == "error":
            return {
                **answer,
                "version_id": version_id,
                "error": (
                    f"The model of version {version_id} was not kept in your Kiln account, so "
                    f"nothing was pushed: {read_refusal(answer).words('Kiln did not say why.')}"
                ),
            }, None, {}
        kept.add(sha)
    for version_id, path in (left_out or {}).items():
        if not limit or version_id in shas:
            continue
        try:
            size = path.stat().st_size
            if size > limit:
                shas[version_id] = _file_sha256(path)
                stayed[version_id] = {"bytes": size, "limit_bytes": limit, "path": str(path), "offer": offer}
        except OSError:
            continue
    for version in body["versions"]:
        version_id = version["version_id"]
        if version_id in stayed:
            version[_STAYS_HERE] = {"sha256": shas[version_id], "bytes": stayed[version_id]["bytes"]}
        elif version_id in shas:
            version["mesh_sha256"] = shas[version_id]
    return None, listed, stayed


def _model_limit(answer: dict[str, Any]) -> int:
    """The largest model the account keeps, in bytes, when its answer states
    one and says it keeps a version past it as a record; else ``0``."""
    said = answer.get(_MODEL_LIMIT)
    if not isinstance(said, dict) or said.get("keeps_record") is not True:
        return 0
    most = said.get("max_bytes")
    return most if isinstance(most, int) and not isinstance(most, bool) and most > 0 else 0


def _slim_offer(answer: dict[str, Any]) -> dict[str, str]:
    """The offer the account makes for a model past its limit: its sentence,
    the tool that does it and the parameter that names a size, each as the
    account worded it; ``{}`` when its answer makes none."""
    said = answer.get(_MODEL_LIMIT)
    offer = said.get("offer") if isinstance(said, dict) else None
    if not isinstance(offer, dict):
        return {}
    wanted = {key: offer.get(key) for key in ("said", "tool", "size_param")}
    if not all(isinstance(v, str) and v for v in wanted.values()):
        return {}
    most, instead = offer.get("max_triangles"), offer.get("too_detailed_said")
    if isinstance(most, int) and not isinstance(most, bool) and most > 0 and isinstance(instead, str) and instead:
        wanted.update(max_triangles=most, too_detailed_said=instead)
    return wanted


def _stated_triangles(path: str) -> int | None:
    """The triangle count a binary STL states in its header, when its size
    agrees; ``None`` for any other file."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(84)
        count = int.from_bytes(head[80:84], "little") if len(head) == 84 else -1
        return count if count >= 0 and 84 + 50 * count == os.path.getsize(path) else None
    except OSError:
        return None


def _slim_offers(stayed: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """The one call that makes a slimmer copy, for each model that stayed
    here, when the account offered one.  Shown first, saved on a yes."""
    offers = []
    for version_id, fact in stayed.items():
        offer = fact.get("offer") or {}
        if not offer:
            continue
        most = offer.get("max_triangles")
        count = _stated_triangles(fact["path"]) if most else None
        if count is not None and count > most:
            # More detail than the account's servers slim at once: the way
            # out is said instead, and no call is offered that would refuse.
            offers.append({"version_id": version_id, "said": offer["too_detailed_said"], "withheld": "too_detailed"})
            continue
        offers.append({
            "version_id": version_id,
            "said": offer["said"],
            "tool": offer["tool"],
            "arguments": {
                "file_path": fact["path"],
                offer["size_param"]: round(fact["limit_bytes"] / (1024 * 1024), 1),
            },
            "needs_your_yes": True,
        })
    return offers


def _megabytes(size: int) -> str:
    """*size* bytes in megabytes, rounded up to a tenth."""
    return f"{math.ceil(size / (1024 * 1024) * 10) / 10:.1f}"


def _version_label(recipe: Any, version_id: Any) -> str:
    number = recipe.get("version") if isinstance(recipe, dict) else None
    if isinstance(number, int) and not isinstance(number, bool) and number > 0:
        return f"version {number}"
    return f"version {str(version_id)[:12]}"


def _said_models_stayed(body: dict[str, Any], stayed: dict[str, dict[str, int]]) -> list[str]:
    """One sentence for each version a push sent without its model."""
    recipes = {s["version_id"]: s.get("recipe_dict") for s in body.get("provenance_sidecars") or []}
    said = []
    for version_id, fact in stayed.items():
        label = _version_label(recipes.get(version_id), version_id)
        said.append(
            f"The model of {label} is {_megabytes(fact['bytes'])} MB and your Kiln account keeps "
            f"models of up to {fact['limit_bytes'] // (1024 * 1024)} MB, so {label} went to your "
            "account as a record without its model. The model stays on this computer; a pull or "
            "clone on another computer brings the record and says the same. Everything else on "
            "the branch was pushed."
        )
    return said


def _said_models_elsewhere(answer: dict[str, Any]) -> list[str]:
    """One sentence for each version an answer brought as a record without
    its model: the model is on the computer that made it."""
    said = []
    for sidecar in answer.get("provenance_sidecars") or []:
        recipe = sidecar.get("recipe_dict") if isinstance(sidecar, dict) else None
        note = recipe.get(_NOT_KEPT) if isinstance(recipe, dict) else None
        size = note.get("bytes") if isinstance(note, dict) else None
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            continue
        limit = note.get("limit_bytes")
        kept_up_to = (
            f", which keeps models of up to {limit // (1024 * 1024)} MB"
            if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0 else ""
        )
        said.append(
            f"The model of {_version_label(recipe, sidecar.get('version_id'))} ({_megabytes(size)} MB) "
            f"is not in your Kiln account{kept_up_to}. It is kept on the computer it was made on; "
            "its record is here without the model."
        )
    return said


def _notes_listed(answer: dict[str, Any]) -> dict[str, dict[str, str]] | None:
    """The notes a "which models do you keep" answer lists, ``{sha256:
    {suffix: fingerprint}}``; ``None`` when it lists none at all."""
    listed = answer.get(_MODEL_NOTES)
    if not isinstance(listed, dict):
        return None
    return {
        sha: {suffix: fp for suffix, fp in notes.items() if isinstance(suffix, str) and isinstance(fp, str)}
        for sha, notes in listed.items()
        if _is_fingerprint(sha) and isinstance(notes, dict)
    }


def _carry_notes(
    body: dict[str, Any], meshes: dict[str, Path], listed: dict[str, dict[str, str]] | None,
) -> None:
    """Put into *body* the notes beside each model the account lacks or keeps
    differently, once a model, in the recipe of the newest version naming it.

    Nothing when *listed* is ``None``.  A note goes only when it names its
    model's bytes and its fingerprint differs from the one *listed* gives.
    Newest version first, until the notes would take more than half of
    :data:`CLOUD_REQUEST_LIMIT`; the notes of a model past that stay here
    for a later push, and are logged.
    """
    if listed is None:
        return
    from kiln.history_vault import NOTES_KEY, _read_note, note_describes, note_suffixes

    model_of = {v["version_id"]: v.get("mesh_sha256") for v in body["versions"]}
    room = CLOUD_REQUEST_LIMIT // 2
    done: set[str] = set()
    left: set[str] = set()
    for sidecar in reversed(body["provenance_sidecars"]):
        sha, mesh = model_of.get(sidecar["version_id"]), meshes.get(sidecar["version_id"])
        if not _is_fingerprint(sha) or sha in done or mesh is None:
            continue
        done.add(sha)
        account = listed.get(sha) or {}
        new: dict[str, str] = {}
        for suffix in note_suffixes():
            raw = _read_note(Path(str(mesh) + suffix))
            if raw is None or not note_describes(raw, sha):
                continue
            if account.get(suffix) != hashlib.sha256(raw).hexdigest():
                new[suffix] = base64.b64encode(raw).decode("ascii")
        if not new:
            continue
        size = sum(len(suffix) + len(b64) for suffix, b64 in new.items())
        if size > room:
            left.add(sha)
            continue
        sidecar["recipe_dict"][NOTES_KEY] = new
        room -= size
    if left:
        logger.warning(
            "history: the notes of %d model(s) stay on this computer for a later push; "
            "with the newer ones they would take this push past what one request may carry",
            len(left),
        )


def pull(
    tool: str,
    design_id: str,
    branch_id: str | None = None,
    branch_name: str | None = None,
    since_version_id: str | None = None,
    *,
    vault: Any = None,
) -> dict[str, Any]:
    """Bring one branch of the person's Kiln account, and the design's proven
    recipes, onto this computer."""
    from kiln.history_vault import _main_branch_id

    if branch_id == _main_branch_id(design_id):
        # The id this computer makes for ``main`` before the account has
        # given one: the account knows the branch by its name.
        branch_id, branch_name = None, branch_name or "main"
    if not branch_id and not branch_name:
        branch_name = "main"
    body = {"branch_id": branch_id, "branch_name": branch_name, "since_version_id": since_version_id}
    path = f"/api/cloud/designs/{_quote(design_id)}/branches/pull"
    return _bring_here(
        tool, design_id, lambda named: _request(tool, "POST", path, _asking(body, named)), vault, doing="pull",
    )


def clone(tool: str, design_id: str, *, vault: Any = None) -> dict[str, Any]:
    """Bring a whole design, and its proven recipes, from the person's Kiln
    account onto this computer."""
    path = f"/api/cloud/designs/{_quote(design_id)}/clone"
    return _bring_here(
        tool, design_id, lambda named: _request(tool, "POST", path, _asking({}, named)), vault, doing="clone",
    )


def _judged(tool: str, design_id: str, answer: dict[str, Any], vault: Any, doing: str) -> Any:
    """*answer* judged against the tie of *design_id*'s folder here
    (:func:`kiln.design_tie.judge`)."""
    from kiln import design_tie
    from kiln.history_vault import _design_folder

    return design_tie.judge(
        design_id, _design_folder(design_id), answer, doing=doing,
        here=lambda: vault.version_ids(design_id), tool=tool,
    )


def _asking(body: dict[str, Any], models_named: bool) -> dict[str, Any]:
    """*body*, asking for an answer that names its models when *models_named*."""
    return {**body, _MESH_TRANSPORT: _BY_FINGERPRINT} if models_named else body


def _bring_here(tool: str, design_id: str, ask: Any, vault: Any, *, doing: str) -> dict[str, Any]:
    """Ask for a pull or clone answer naming its models, fetch the ones this
    computer lacks, and keep the history here.

    *ask(models_named)* sends the request.  An answer carrying its models (a
    server that predates naming them) is kept as it came; when a model
    cannot come on its own the request is sent again for an answer carrying
    them.  A model whose bytes are not the fingerprint asked for, or one
    that could not be fetched, stops the pull before anything is recorded.

    An answer about a design other than the one this computer's folder is
    synced with is refused before any model is fetched or anything recorded
    (:mod:`kiln.design_tie`); a folder synced with none is tied to this
    design once its history is kept.
    """
    from kiln import design_tie
    from kiln.history_vault import HistoryVault

    answer = ask(True)
    if answer.get("status") == "error":
        return answer
    own = vault is None
    vault = vault or HistoryVault()
    try:
        verdict = _judged(tool, design_id, answer, vault, doing)
        if verdict.refused is not None:
            return verdict.refused
        kept: dict[str, str] = {}
        models: dict[str, Any] | None = None
        if answer.get(_MESH_TRANSPORT) == _BY_FINGERPRINT:
            fetched = _fetch_models(tool, answer, vault)
            if fetched is None:
                answer = ask(False)
                if answer.get("status") == "error":
                    return answer
                verdict = _judged(tool, design_id, answer, vault, doing)
                if verdict.refused is not None:
                    return verdict.refused
            elif fetched.get("status") == "error":
                return fetched
            else:
                kept, models = fetched["kept"], fetched["models"]
        carried = _notes_carried(answer)
        from kiln.version_numbers import NumbersNotTaken

        try:
            applied = vault.apply_remote({**answer, "design_id": design_id}, kept_models=kept)
        except NumbersNotTaken as exc:
            # Nothing was laid down: a pulled version is never filed beside a
            # version here that still holds its number.
            return {"status": "error", "code": "NUMBERS_NOT_TAKEN", "error": _plain_words.sentence(exc), "design_id": design_id, **_plain_words.detail_field(exc)}
        tie = design_tie.keep(verdict)
        notes = _bring_notes(tool, answer, carried, vault)
        recipes = _bring_recipes(tool, design_id, vault)
    finally:
        if own:
            vault.close()
    out = {"status": "success", "applied": applied, "design_id": design_id, "proven_recipes": recipes}
    said = (applied.get("numbers_here") or {}).get("said") if isinstance(applied, dict) else None
    if said:
        out["said_numbers"] = said
    if tie:
        out["tie"] = tie
        if tie.get("said"):
            out["said_tie"] = tie["said"]
    kept_heads = (applied.get("heads_kept_here") or {}) if isinstance(applied, dict) else {}
    followed = (applied.get("heads_followed_here") or {}) if isinstance(applied, dict) else {}
    said_heads = [_said_head_kept(design_id, name, why) for name, why in sorted(kept_heads.items())]
    said_heads += [
        f"{name} of {design_id} now follows your Kiln account. This computer's own versions are on "
        f"{copy}: nothing was merged or lost."
        for name, copy in sorted(followed.items())
    ]
    if said_heads:
        out["said_heads"] = " ".join(said_heads)
    if models is not None:
        out["models"] = models
    if notes:
        out["notes"] = notes
    elsewhere = _said_models_elsewhere(answer)
    if elsewhere:
        out["models_kept_elsewhere"] = elsewhere
        out["said_models"] = " ".join(elsewhere)
    return out


def _said_head_kept(design_id: str, name: str, why: str) -> str:
    """What a person is told when a pull left a branch here where it was."""
    if why == "went another way":
        push = kiln_command("cloud push", design_id)
        pull = kiln_command("cloud pull", design_id)
        return (
            f"{name} of {design_id} on this computer and in your Kiln account went different ways, so "
            f"it stayed as it is here and nothing was merged. Run `{push}` first: your account keeps "
            f"this computer's work as a branch of its own. Then `{pull}` brings the account's {name} here."
        )
    return (
        f"{name} of {design_id} on this computer has versions your Kiln account does not, so it stayed "
        "on them. Push the branch to send them."
    )


def _notes_carried(answer: dict[str, Any]) -> dict[str, dict[str, bytes]]:
    """Take the notes an answer's recipes carry out of them, by version, decoded.

    An answer is not meant to carry notes; one that does has them lifted out
    here so no recipe kept on this computer holds them, and kept beside the
    model only when they name its bytes (:func:`_bring_notes`).
    """
    from kiln.history_vault import MAX_NOTE_BYTES, NOTES_KEY, note_suffixes

    out: dict[str, dict[str, bytes]] = {}
    for sidecar in answer.get("provenance_sidecars") or []:
        recipe = sidecar.get("recipe_dict") if isinstance(sidecar, dict) else None
        if not isinstance(recipe, dict) or NOTES_KEY not in recipe:
            continue
        carried = recipe.pop(NOTES_KEY)
        if not isinstance(carried, dict) or not isinstance(sidecar.get("version_id"), str):
            continue
        notes: dict[str, bytes] = {}
        for suffix, encoded in carried.items():
            if suffix not in note_suffixes() or not isinstance(encoded, str):
                continue
            try:
                raw = base64.b64decode(encoded, validate=True)
            except (ValueError, TypeError):
                continue
            if raw and len(raw) <= MAX_NOTE_BYTES:
                notes[suffix] = raw
        if notes:
            out[sidecar["version_id"]] = notes
    return out


def _model_of(version: dict[str, Any], recipe: dict[str, Any]) -> str | None:
    """The fingerprint of a version's model: the one it names, or the
    SHA-256 of the bytes its recipe carries."""
    sha = version.get("mesh_sha256")
    if _is_fingerprint(sha):
        return sha
    encoded = recipe.get("mesh_bytes_b64")
    if not isinstance(encoded, str) or not encoded:
        return None
    try:
        return hashlib.sha256(base64.b64decode(encoded)).hexdigest()
    except (ValueError, TypeError):
        return None


def _bring_notes(
    tool: str, answer: dict[str, Any], carried: dict[str, dict[str, bytes]], vault: Any,
) -> dict[str, Any] | None:
    """Keep beside each model a pull or clone brought the notes this computer lacks.

    Notes an answer carried in its recipes (*carried*) are kept first.  Then
    the "which models do you keep" question is asked, with notes, of every
    model kept here; each listed note this computer does not already keep
    beside the model naming the same bytes is fetched, one a request, and
    kept when it is at most :data:`kiln.history_vault.MAX_NOTE_BYTES` and
    names its model's bytes.  An answer listing no notes, a refused or
    failed question, or a note that cannot be fetched leaves the pull as it
    is.  Returns what was fetched, or ``None`` when nothing was asked of a
    server that lists notes.
    """
    from kiln.history_vault import MAX_NOTE_BYTES, note_describes, note_suffixes

    recipes = {
        r["version_id"]: r.get("recipe_dict") if isinstance(r.get("recipe_dict"), dict) else {}
        for r in answer.get("provenance_sidecars") or []
        if isinstance(r, dict) and isinstance(r.get("version_id"), str)
    }
    shas: set[str] = set()
    for version in answer.get("versions") or []:
        if not isinstance(version, dict) or not isinstance(version.get("version_id"), str):
            continue
        sha = _model_of(version, recipes.get(version["version_id"]) or {})
        if sha is None or vault.mesh_path(sha) is None:
            continue
        shas.add(sha)
        for suffix, raw in (carried.get(version["version_id"]) or {}).items():
            if suffix not in vault.notes_beside(sha):
                vault.keep_note(sha, suffix, raw)
    if not shas:
        return None
    wanted = sorted(shas)
    listed: dict[str, dict[str, str]] = {}
    for start in range(0, len(wanted), _MAX_FINGERPRINTS_ASKED):
        said = _request(
            tool, "POST", "/api/cloud/meshes/stored",
            {"sha256s": wanted[start:start + _MAX_FINGERPRINTS_ASKED], _MODEL_NOTES: True},
        )
        batch = None if said.get("status") == "error" else _notes_listed(said)
        if batch is None:
            if said.get("status") == "error" and said.get("http_status") not in (404, 405):
                logger.warning("history: the notes beside the pulled models were not asked for: %s",
                               read_refusal(said).said or read_refusal(said).code)
            return None
        listed.update(batch)
    fetched, left = 0, 0
    for sha in wanted:
        here = vault.notes_beside(sha)
        for suffix in note_suffixes():
            if suffix not in (listed.get(sha) or {}) or suffix in here:
                continue
            name = suffix.strip(".").removesuffix(".json")
            got = _fetch_raw(tool, f"/api/cloud/meshes/{sha}/notes/{_quote(name)}")
            raw = got.get("content") if got.get("status") != "error" else None
            if (
                not isinstance(raw, bytes) or not raw or len(raw) > MAX_NOTE_BYTES
                or not note_describes(raw, sha) or not vault.keep_note(sha, suffix, raw)
            ):
                left += 1
                logger.warning("history: the %s note of model %s stays in the account: %s",
                               suffix, sha[:12], read_refusal(got).words("it does not name the model"))
                continue
            fetched += 1
    return {"fetched": fetched, "left_in_account": left}


def _fetch_models(tool: str, answer: dict[str, Any], vault: Any) -> dict[str, Any] | None:
    """Keep here, once each, the models an answer names and this computer lacks.

    Returns ``{"kept": {version_id: sha256}, "models": <what happened>}``;
    ``None`` when a model cannot come on its own (a server without the
    route, or a model larger than one fetch hands back), so the caller asks
    for the models inside the answer; or the refusal to answer with, when a
    model's bytes are not the fingerprint asked for or it could not be
    fetched.  Models fetched before a refusal stay kept here, each under its
    own fingerprint, and are not fetched again.
    """
    recipes = {
        r["version_id"]: r.get("recipe_dict") if isinstance(r.get("recipe_dict"), dict) else {}
        for r in answer.get("provenance_sidecars") or []
        if isinstance(r, dict) and isinstance(r.get("version_id"), str)
    }
    kept: dict[str, str] = {}
    missing: dict[str, str] = {}
    fetched: set[str] = set()
    already_here: set[str] = set()
    for version in answer.get("versions") or []:
        if not isinstance(version, dict):
            continue
        version_id, sha = version.get("version_id"), version.get("mesh_sha256")
        if not isinstance(version_id, str) or not _is_fingerprint(sha):
            continue
        if sha in missing:
            continue
        if sha in fetched or vault.mesh_path(sha) is not None:
            kept[version_id] = sha
            if sha not in fetched:
                already_here.add(sha)
            continue
        got = _fetch_model(tool, sha)
        if got.get("status") == "error":
            status, code = got.get("http_status"), got.get("code")
            if status == 404 and code == "MESH_NOT_FOUND":
                # Kiln keeps no bytes for it: the version is recorded without
                # its model, as an answer carrying the models would have had it.
                missing[sha] = version_id
                continue
            if status in (404, 405) or code == "MESH_TOO_LARGE":
                return None
            return {
                **got,
                "version_id": version_id,
                "error": (
                    f"The model of version {version_id} could not be brought from your Kiln "
                    f"account, so nothing was pulled: {read_refusal(got).words('Kiln did not say why.')}"
                ),
            }
        data = got["content"]
        read = hashlib.sha256(data).hexdigest()
        if read != sha:
            return {
                **_refused(
                    tool, "MESH_FINGERPRINT_MISMATCH",
                    f"The model Kiln's servers sent for version {version_id} is not {sha[:12]} "
                    f"(its bytes are {read[:12]}), so nothing was pulled.",
                ),
                "version_id": version_id,
            }
        vault.keep_mesh(data, recipes.get(version_id) or {})
        kept[version_id] = sha
        fetched.add(sha)
    return {
        "kept": kept,
        "models": {
            "by_fingerprint": True,
            "fetched": len(fetched),
            "already_here": len(already_here),
            "missing": [{"version_id": v, "mesh_sha256": s} for s, v in missing.items()],
        },
    }


def _is_fingerprint(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _fetch_model(tool: str, sha: str) -> dict[str, Any]:
    """One model by its fingerprint, sitting out the API's request rate."""
    return _fetch_raw(tool, f"/api/cloud/meshes/{sha}")


def _fetch_raw(tool: str, path: str) -> dict[str, Any]:
    """One file's own bytes from *path*, sitting out the API's request rate."""
    waits = 0
    while True:
        got = _request(tool, "GET", path, raw=True)
        wait = got.get("retry_after") if got.get("http_status") == 429 else None
        if not isinstance(wait, int) or waits >= _RATE_WAITS_PER_MODEL or not 0 < wait <= _RATE_WAIT_MAX_S:
            return got
        waits += 1
        _sleep(wait)


def _sleep(seconds: float) -> None:
    import time

    time.sleep(seconds)


def remote_branches(tool: str, design_id: str) -> dict[str, Any]:
    """The branches of a design in the person's Kiln account."""
    answer = _request(tool, "GET", f"/api/cloud/designs/{_quote(design_id)}/branches")
    if answer.get("status") == "error":
        return answer
    branches = answer.get("items") if "items" in answer else answer.get("branches", [])
    return {"status": "success", "design_id": design_id, "branches": branches or []}


#: The fields of a release row the cloud release push takes.
_RELEASE_PUSH_FIELDS = (
    "release_id", "version_id", "name", "naming_scheme", "manifest",
    "signature_b64", "public_key_pem", "signed_at", "signed_by",
)


def push_release(tool: str, release_id: str, *, vault: Any = None) -> dict[str, Any]:
    """Send one signed release from this computer's records to the person's account."""
    from kiln.history_vault import HistoryVault

    own = vault is None
    vault = vault or HistoryVault()
    try:
        row = vault._conn.execute(
            "SELECT design_id, record FROM releases WHERE release_id = ?", (release_id,)
        ).fetchone()
        locked = None if row is None else lock_refusal(
            tool, [str(row["design_id"])], vault=vault, doing="save its release to your Kiln account",
        )
    finally:
        if own:
            vault.close()
    if row is None:
        return _refused(tool, "RELEASE_NOT_FOUND", f"No release {release_id} on this computer.")
    if locked is not None:
        return locked
    import json

    record = json.loads(row["record"])
    body = {k: record.get(k) for k in _RELEASE_PUSH_FIELDS}
    design_id = str(row["design_id"])
    answer = _request(tool, "POST", f"/api/cloud/designs/{_quote(design_id)}/releases/push", body)
    if answer.get("status") == "error":
        return answer
    return {"status": "success", "release_id": release_id, "design_id": design_id, "push": answer}


def remote_releases(tool: str, design_id: str) -> dict[str, Any]:
    """The signed releases of a design in the person's Kiln account."""
    answer = _request(tool, "GET", f"/api/cloud/designs/{_quote(design_id)}/releases")
    if answer.get("status") == "error":
        return answer
    releases = answer.get("items") if "items" in answer else answer.get("releases", [])
    return {"status": "success", "design_id": design_id, "releases": releases or []}


# ---------------------------------------------------------------------------
# Automatic saving to the account (Kiln Pro, off until the person turns it on)
# ---------------------------------------------------------------------------

#: The account's switch, where it lives and how long a reading of it stands.
_PREFS_PATH = "/api/cloud/user/prefs"
_PREFS_TOOL = "cloud_auto_push"
_PREFS_KEY = "account_prefs"
_PREFS_FRESH_S = 60.0
#: A save waits this long at most for the switch to be read.
_PREFS_WAIT_S = 10.0
#: Kept here once the person has been told automatic saving exists.
_OFFER_KEY = "auto_push_offered"
#: The saved version of a design at which the offer is made.
_OFFER_AT_VERSIONS = 3
#: What the account says about keeping a design there, when it has something
#: to say to this person (``account_save_offer`` in the prefs answer): the
#: words are the servers', carried as sent.
_SAVE_OFFER_FIELD = "account_save_offer"
#: Kept here once this computer has said it, so it is said once.
_SAVE_OFFER_KEY = "account_save_offered"
#: What an automatic push is, to the push it runs.
_AUTO_PUSH_TOOL = "cloud_push_branch"
#: Turning it on asks for the person's second factor, which only the account
#: page can, so the offer names that page rather than a command.
_TURN_ON = "app.kiln3d.com/settings/account"


def _read_prefs(vault: Any, *, fresh: bool = False) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """The account's automatic-saving switch, as ``(prefs, miss)``.

    Read at most once a minute and kept in this computer's records between
    readings.  When it cannot be read, *prefs* is ``None`` and *miss* is why,
    with the last reading under ``last``: a push waits for a reading it can
    trust rather than act on an old one.  ``can_auto_backup`` is what the
    account allows; an answer that does not say counts as not allowed.
    """
    kept = vault.setting(_PREFS_KEY)
    kept = kept if isinstance(kept, dict) else None
    if not fresh and kept is not None:
        age = time.time() - float(kept.get("read_at") or 0.0)
        if 0.0 <= age < _PREFS_FRESH_S:
            return kept, None
    answer = _request(_PREFS_TOOL, "GET", _PREFS_PATH, timeout=_PREFS_WAIT_S)
    if answer.get("status") == "error":
        return None, {**answer, "last": kept}
    prefs = {
        "auto_backup": answer.get("auto_backup") is True,
        "is_set": answer.get("is_set") is True,
        "can_auto_backup": answer.get("can_auto_backup") if isinstance(answer.get("can_auto_backup"), bool) else None,
        "read_at": time.time(),
    }
    offer = answer.get(_SAVE_OFFER_FIELD)
    if isinstance(offer, dict) and isinstance(offer.get("line"), str) and offer["line"].strip():
        prefs["save_offer"] = {"line": offer["line"].strip(), "offered": offer.get("offered")}
    vault.set_setting(_PREFS_KEY, prefs)
    return prefs, None


def _pushes(prefs: dict[str, Any] | None) -> bool:
    return bool(prefs and prefs.get("auto_backup") is True and prefs.get("can_auto_backup") is True)


def _account_save_offer(
    design_id: str, prefs: dict[str, Any] | None, vault: Any, branch_id: str | None = None,
) -> dict[str, Any] | None:
    """The one-time word that a design saved here can be kept in the person's
    Kiln account too, or ``None``.

    Said only when the account has it to say and says it was never said
    (anything else, an account that could not be read included, says
    nothing), and only once the account has recorded it: a record that did
    not land means no word, so it is never said twice.  The sentence about
    the account is the servers'.

    ``said`` is for a person talking to an AI app: it ends by offering to
    save the design there, and ``if_yes`` names the call that does it, so
    nobody in a chat is handed a command.  ``said_in_terminal`` is for a
    person at the terminal, and names the command instead.
    """
    offer = (prefs or {}).get("save_offer")
    if not isinstance(offer, dict) or offer.get("offered") is not False or vault.setting(_SAVE_OFFER_KEY):
        return None
    marked = _request(_PREFS_TOOL, "PUT", _PREFS_PATH, {_SAVE_OFFER_KEY: True}, timeout=_PREFS_WAIT_S)
    if not isinstance(marked, dict) or marked.get("status") != "success":
        return None
    vault.set_setting(_SAVE_OFFER_KEY, {"offered_at": time.time()})
    vault.set_setting(_PREFS_KEY, {**prefs, "save_offer": {**offer, "offered": True}})
    command = kiln_command("cloud push", design_id)
    said = f"Saved on this computer. {offer['line']}"
    out: dict[str, Any] = {
        "said": f"{said} Want me to save it there?",
        "said_in_terminal": f"{said} `{command}` saves it there.",
        "command": command,
    }
    if branch_id:
        out["if_yes"] = {"tool": _AUTO_PUSH_TOOL, "arguments": {"design_id": design_id, "branch_id": branch_id}}
    return out


def _after_change(
    changed: dict[str, list[str]], *, offer_due: bool, vault: Any, saved_design: str | None = None,
) -> dict[str, Any]:
    """What a change kept on this computer adds to its answer.

    ``auto_push``: each branch in *changed* (design id to branch ids) pushed
    to the account when automatic saving is on, through :func:`push`, so a
    lock and everything else a push honors apply.  ``auto_push_offer``: the
    one-time word that automatic saving exists, when *offer_due*, the
    account allows it and the person has never set it.  Neither is added
    when there is nothing to say.  ``account_save_offer``: for a version
    saved here (*saved_design*), the one-time word that the account can keep
    the design too (:func:`_account_save_offer`).
    """
    offer_due = offer_due and not vault.setting(_OFFER_KEY)
    if not changed and not offer_due:
        return {}
    prefs, miss = _read_prefs(vault)
    out: dict[str, Any] = {}
    if saved_design and prefs is not None and not _pushes(prefs):
        try:
            branches = changed.get(saved_design) or []
            save_offer = _account_save_offer(saved_design, prefs, vault, branches[0] if branches else None)
        except Exception:  # noqa: BLE001 -- the version is saved; the word is the extra
            logger.debug("history: the account-save word was not said", exc_info=True)
            save_offer = None
        if save_offer:
            out[_SAVE_OFFER_FIELD] = save_offer
    if changed and prefs is None and _pushes((miss or {}).get("last")):
        out["auto_push"] = {
            "pushed": False,
            "code": (miss or {}).get("code"),
            "said": (
                "Kiln could not check your automatic-saving setting just now, so nothing was "
                f"saved to your Kiln account. It is kept on this computer; `{kiln_command('cloud push')}` sends it."
            ),
            "branches": [],
        }
    elif changed and _pushes(prefs):
        out["auto_push"] = _auto_push(changed, vault)
    if offer_due and prefs is not None and not prefs.get("is_set") and prefs.get("can_auto_backup") is True:
        out["auto_push_offer"] = {
            "said": (
                "Kiln can save each design's history to your Kiln account after every save on "
                "this computer; it stays off until you turn it on."
            ),
            "turn_on": _TURN_ON,
        }
        vault.set_setting(_OFFER_KEY, {"offered_at": time.time()})
    return out


def _auto_push(changed: dict[str, list[str]], vault: Any) -> dict[str, Any]:
    """Push each changed branch; one line per branch on what became of it."""
    rows: list[dict[str, Any]] = []
    for design_id, branch_ids in changed.items():
        for branch_id in branch_ids:
            name = (vault.branch(branch_id) or {}).get("name") or branch_id
            answer = push(_AUTO_PUSH_TOOL, design_id, branch_id, vault=vault)
            row: dict[str, Any] = {
                "design_id": design_id, "branch_id": answer.get("branch_id") or branch_id, "branch": name,
                "pushed": answer.get("status") == "success",
            }
            if answer.get("kept_as"):
                row["kept_as"] = answer["kept_as"]
                row["said"] = answer["said"]
            elif row["pushed"]:
                row["said"] = f"Saved {name} of {design_id} to your Kiln account."
            elif answer.get("code") == LOCKED_CODE:
                row["code"] = LOCKED_CODE
                row["said"] = read_refusal(answer).words()
            else:
                row["code"] = answer.get("code")
                why = read_refusal(answer).words("Kiln's servers did not keep it.").rstrip(".")
                if _diverged(answer):
                    why = "the branch in your Kiln account moved on another computer"
                row["said"] = (
                    f"Kiln did not save {name} of {design_id} to your Kiln account automatically "
                    f"({why}). It is kept on this computer; "
                    f"`{kiln_command('cloud push', design_id)}` sends it."
                )
            rows.append(row)
    return {"pushed": all(r["pushed"] for r in rows), "said": " ".join(r["said"] for r in rows), "branches": rows}


def after_local_save(design_id: str, *, vault: Any = None) -> dict[str, Any]:
    """What a version saved on this computer adds to the save's answer.

    For an install without kiln-pro (kiln-pro saves its own): the version
    is recorded on the design's checked-out branch, that branch is pushed
    to the account when automatic saving is on, and the one-time offer is
    made when the design reaches its third saved version.  Best effort: a
    push that fails or is refused never fails the save, and says so.
    """
    try:
        with _opened(vault) as v:
            if not v.sync_from_library(design_id):
                return {}
            branch = v.checked_out(design_id)
            changed = {design_id: [branch["branch_id"]]} if branch else {}
            offer_due = v.version_count(design_id) >= _OFFER_AT_VERSIONS
            return _after_change(changed, offer_due=offer_due, vault=v, saved_design=design_id)
    except Exception:  # noqa: BLE001 -- the version is saved; this is the extra
        logger.warning("history: the step after saving %s failed", design_id, exc_info=True)
        return {}


def auto_push_setting(state: str, *, vault: Any = None) -> dict[str, Any]:
    """Turn automatic saving to the account ``on`` or ``off``, or read its ``status``.

    The switch lives in the person's Kiln account; Kiln's servers decide
    whether their plan includes it and refuse in their own words when not.
    """
    if state not in ("on", "off", "status"):
        return _refused(_PREFS_TOOL, "INVALID_INPUT", "Say on, off or status.")
    if state != "status":
        answer = _request(_PREFS_TOOL, "PUT", _PREFS_PATH, {"auto_backup": state == "on"}, timeout=_PREFS_WAIT_S)
        if answer.get("status") == "error":
            return answer
    with _opened(vault) as v:
        prefs, miss = _read_prefs(v, fresh=True)
    if prefs is None:
        if state == "status":
            return {k: val for k, val in (miss or {}).items() if k != "last"}
        prefs = {"auto_backup": state == "on", "is_set": True, "can_auto_backup": None}
    on, allowed = prefs.get("auto_backup") is True, prefs.get("can_auto_backup")
    if on and allowed is True:
        said = (
            "Automatic saving is on: after each save on this computer, Kiln saves the design's "
            "history to your Kiln account. Designs locked to this computer are never saved there."
        )
    elif on and allowed is False:
        said = (
            "Automatic saving is on in your Kiln account, but your plan does not include it, "
            "so nothing is saved automatically."
        )
    elif on:
        said = (
            "Automatic saving is on in your Kiln account, but Kiln's servers did not confirm "
            "your plan includes it, so nothing is saved automatically yet."
        )
    else:
        said = "Automatic saving is off: a design is saved to your Kiln account only when you push it."
    return {
        "status": "success",
        "auto_push": "on" if on else "off",
        "is_set": prefs.get("is_set") is True,
        "can_auto_backup": allowed is True,
        "said": said,
    }


#: The cloud routes of each library kind, and the CLI's word for it.
_LIBRARY_ROUTE = {"features": "features", "presets": "presets"}


def push_library(tool: str, kind: str, item_id: str, branch_id: str, *, design_id: str | None = None,
                 vault: Any = None) -> dict[str, Any]:
    """Send one branch of a feature or preset from this computer to the account.

    A picture or part that does not fit in what one push carries stays here:
    its version goes without it, and the answer names each under
    ``assets_stayed_here`` (and in ``said_assets``, one line to show).
    """
    from kiln.history_vault import LIBRARY_KINDS, HistoryVault

    own = vault is None
    vault = vault or HistoryVault()
    stayed: list[dict[str, Any]] = []
    try:
        payload = vault.library_branch_payload(kind, item_id, branch_id, left_out=stayed)
        if payload is None:
            return _refused(tool, "BRANCH_NOT_FOUND", f"No branch {branch_id} of {item_id} on this computer.")
        design_id, payload, left_out = without_locked_designs(design_id, payload, kind, vault=vault)
    finally:
        if own:
            vault.close()
    body = {**payload, "design_id": design_id}
    answer = _request(tool, "POST", f"/api/cloud/{_LIBRARY_ROUTE[kind]}/{_quote(item_id)}/branches/push", body)
    if answer.get("status") == "error":
        return answer
    out = {"status": "success", "push": answer, "item_id": item_id, "branch_id": branch_id}
    if left_out:
        out["design_left_out"] = left_out
    went = {v.get(LIBRARY_KINDS[kind]["version"]) for v in body.get("versions") or []}
    said = _said_assets_stayed([fact for fact in stayed if fact["version_id"] in went], answer)
    if said:
        out["assets_stayed_here"] = said
        out["said_assets"] = " ".join(said)
    return out


def _said_assets_stayed(stayed: list[dict[str, Any]], answer: dict[str, Any]) -> list[str]:
    """One sentence for each version a library push sent without its picture
    or part.  A version the account already held (not in the answer's
    ``pushed_versions``, when it lists them) went nowhere and is not named."""
    listed = answer.get("pushed_versions") if isinstance(answer, dict) else None
    said = []
    for fact in stayed:
        if isinstance(listed, list) and fact["version_id"] not in listed:
            continue
        label = _version_label({"version": fact.get("version_number")}, fact["version_id"])
        what = fact["what"]
        said.append(
            f"The {what} of {label} is {_megabytes(fact['bytes'])} MB and one push carries up to "
            f"{fact['limit_bytes'] // (1024 * 1024)} MB of parts and pictures in all, so {label} went "
            f"to your Kiln account without its {what}. The {what} stays on this computer; a pull or "
            f"clone on another computer brings {label} without it. Everything else on the branch was "
            "pushed."
        )
    return said


def pull_library(tool: str, kind: str, item_id: str, branch_id: str | None = None,
                 branch_name: str | None = None, *, vault: Any = None) -> dict[str, Any]:
    """Bring one branch of a feature or preset from the account to this computer."""
    if not branch_id and not branch_name:
        branch_name = "main"
    body = {"branch_id": branch_id, "branch_name": branch_name}
    answer = _request(tool, "POST", f"/api/cloud/{_LIBRARY_ROUTE[kind]}/{_quote(item_id)}/branches/pull", body)
    if answer.get("status") == "error":
        return answer
    return _keep_library_remote(kind, item_id, answer, vault)


def clone_library(tool: str, kind: str, item_id: str, *, vault: Any = None) -> dict[str, Any]:
    """Bring a whole feature or preset from the account to this computer."""
    answer = _request(tool, "POST", f"/api/cloud/{_LIBRARY_ROUTE[kind]}/{_quote(item_id)}/clone", {})
    if answer.get("status") == "error":
        return answer
    return _keep_library_remote(kind, item_id, answer, vault)


def _keep_library_remote(kind: str, item_id: str, answer: dict[str, Any], vault: Any) -> dict[str, Any]:
    from kiln.history_vault import HistoryVault

    own = vault is None
    vault = vault or HistoryVault()
    try:
        applied = vault.apply_library_remote(kind, item_id, answer)
    finally:
        if own:
            vault.close()
    return {"status": "success", "applied": applied, "item_id": item_id}


def push_library_release(tool: str, kind: str, release_id: str, *, vault: Any = None) -> dict[str, Any]:
    """Send a feature or preset release kept on this computer to the account."""
    from kiln.history_vault import HistoryVault

    own = vault is None
    vault = vault or HistoryVault()
    try:
        item_id = vault.library_item_of(kind, "release", release_id)
        record = next(
            (r for r in vault._lib_rows(kind, "release", item_id) if r.get("release_id") == release_id),
            None,
        ) if item_id else None
    finally:
        if own:
            vault.close()
    if record is None:
        return _refused(tool, "RELEASE_NOT_FOUND", f"No release {release_id} on this computer.")
    answer = _request(tool, "POST", f"/api/cloud/{_LIBRARY_ROUTE[kind]}/{_quote(item_id)}/releases/push", record)
    if answer.get("status") == "error":
        return answer
    return {"status": "success", "release_id": release_id, "item_id": item_id, "push": answer}


#: The library cloud doors: the manifest's mode -> (kind, what it does).
_LIBRARY_MODES = {
    "feature_push": ("features", "push"), "feature_pull": ("features", "pull"),
    "feature_clone": ("features", "clone"), "feature_release_push": ("features", "release_push"),
    "preset_push": ("presets", "push"), "preset_pull": ("presets", "pull"),
    "preset_clone": ("presets", "clone"), "preset_release_push": ("presets", "release_push"),
}


def run_local(tool: str, mode: str, kwargs: dict[str, Any]) -> dict[str, Any]:
    """Run the cloud door *mode* for a stub of *tool* on this computer."""
    remote = kwargs.get("remote") or "default"
    if remote != "default":
        return _refused(
            tool, "REMOTE_NOT_AVAILABLE",
            "This install pushes to and pulls from your Kiln account only.",
        )
    if mode in _LIBRARY_MODES:
        kind, does = _LIBRARY_MODES[mode]
        from kiln.history_vault import LIBRARY_KINDS

        if does == "release_push":
            release_id = str(kwargs.get("release_id") or "")
            if not release_id:
                return _refused(tool, "INVALID_INPUT", "release_id is required.")
            return push_library_release(tool, kind, release_id)
        item_id = str(kwargs.get(LIBRARY_KINDS[kind]["id"]) or "")
        if not item_id:
            return _refused(tool, "INVALID_INPUT", f"{LIBRARY_KINDS[kind]['id']} is required.")
        if does == "push":
            branch_id = str(kwargs.get("branch_id") or "")
            if not branch_id:
                return _refused(tool, "INVALID_INPUT", "branch_id is required.")
            return push_library(tool, kind, item_id, branch_id, design_id=kwargs.get("design_id"))
        if does == "pull":
            return pull_library(tool, kind, item_id, kwargs.get("branch_id"), kwargs.get("branch_name"))
        return clone_library(tool, kind, item_id)
    if mode == "release_push":
        release_id = str(kwargs.get("release_id") or "")
        if not release_id:
            return _refused(tool, "INVALID_INPUT", "release_id is required.")
        return push_release(tool, release_id)
    design_id = str(kwargs.get("design_id") or "")
    if not design_id:
        return _refused(tool, "INVALID_INPUT", "design_id is required.")
    if mode == "remote_releases":
        return remote_releases(tool, design_id)
    if mode == "push":
        return push(
            tool, design_id, kwargs.get("branch_id") or None,
            make_room_for=kwargs.get("make_room_for") or None,
        )
    if mode == "pull":
        return pull(
            tool, design_id, kwargs.get("branch_id") or None,
            kwargs.get("branch_name") or None, kwargs.get("since_version_id") or None,
        )
    if mode == "clone":
        return clone(tool, design_id)
    if mode == "remote_branches":
        return remote_branches(tool, design_id)
    return _refused(tool, "UNKNOWN_HISTORY_DOOR", f"Kiln has no way to run {tool} on this computer.")


__all__ = [
    "LOCKED_CODE",
    "after_local_save",
    "auto_push_setting",
    "lock_refusal",
    "served_refusal",
    "set_lock",
    "clone_library",
    "library_items_for_call",
    "pull_library",
    "push_library",
    "push_library_release",
    "SCHEMA_VERSION",
    "call_served",
    "clone",
    "designs_for_call",
    "pull",
    "push",
    "push_release",
    "records_for_call",
    "remote_branches",
    "remote_releases",
    "run_local",
    "take_delta",
]
