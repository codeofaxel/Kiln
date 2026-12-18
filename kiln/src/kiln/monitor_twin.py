"""The live print's local twin — what THIS machine last sliced and printed.

Every print, however it starts (web /create through the bridge, an agent over
MCP, the CLI), is sliced ON THIS MACHINE by the local engine and handed to
the printer from here.  So this machine is the one place the sliced toolpath
reliably exists — and the web Monitor's layer viewer needs exactly that file.

This module is the small ledger that remembers it, written at the engine
chokepoints every door already passes through:

  * :func:`note_sliced` — beside ``_record_slice`` in ``kiln.slicer`` (both
    dialect paths), pairing the slicer's OUTPUT with the mesh it came from.
  * :func:`note_wrapped` — in ``BambuAdapter.wrap_gcode_as_3mf``, because the
    file a Bambu printer receives is the WRAP, while the file the layer
    viewer wants is the raw G-code inside it.
  * :func:`note_print_started` — in ``PrinterAdapter.start_print``'s success
    block (the same single point that counts prints and stamps the job
    clock), which joins the printer-side file name back to the sliced pair
    and RETAINS copies under ``~/.kiln/monitor_twin/``.

The join is exact, never fuzzy: every name compared here was written by this
process during this flow (the slicer's output basename, the wrapper's output
basename, the adapter's uploaded name).  Nothing is ever matched against
cloud artifacts, other machines, or user libraries — that inference class is
explicitly rejected (see the web monitor spec).  When the ledger has no
exact match (a pre-sliced file, a file already on the printer, a print
started by the touchscreen), the active record honestly carries no toolpath
and :func:`publish` refuses with a reason.

Retention is one job per printer, overwritten at the next print start —
a viewing convenience, not an archive.  Everything here is best-effort and
never raises into a print path.
"""

from __future__ import annotations

import gzip
import io
import json
import logging
import os
import re
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from kiln import plain_words as _plain_words
from kiln.api_device import client_headers
from kiln.cli_command import kiln_command
from kiln.served_makes import MAX_MODEL_BYTES

logger = logging.getLogger(__name__)

_TWIN_DIR = Path("~/.kiln/monitor_twin").expanduser()
_SLICES_FILE = _TWIN_DIR / "slices.json"
_ACTIVE_FILE = _TWIN_DIR / "active.json"
#: Kiln's record of the copies it finished for a printer's screen: each the
#: SHA-256 of the file finished and of the copy made from it.
_FINISHED_FILE = _TWIN_DIR / "finished.json"
_MAX_FINISHED_ENTRIES = 256
_FULL_SHA256 = re.compile(r"[0-9a-f]{64}")

#: Recent-slice ledger depth.  Every G-code or wrap path belongs to the newest
#: row that wrote it, so re-slicing a model to the same path adds no rows (see
#: :func:`note_sliced`).  A machine slices a handful of jobs between prints;
#: eight covers every real flow without growing a history.
_MAX_SLICE_ENTRIES = 8

#: Retention ceilings.  Past these the twin quietly isn't retained — a
#: pathological file must not fill the user's disk for a preview.
#:
#: Both mirror what the server will actually ACCEPT, deliberately.  A file
#: retained above the server's cap can only ever be uploaded and refused,
#: which spends the user's uplink to earn a 413.  G-code compresses ~10x,
#: so 512 MB raw is the honest twin of the 48 MB compressed cap; the mesh
#: is uploaded as-is, so its ceiling is the largest model Kiln's servers
#: keep, read from the one place this computer states it.
_MAX_GCODE_BYTES = 512 * 1024 * 1024
_MAX_MESH_BYTES = MAX_MODEL_BYTES

#: Upload ceiling for the compressed toolpath — mirrors the server's cap.
_MAX_GCODE_GZ_UPLOAD = 48 * 1024 * 1024

#: Read granularity for the streaming compressor.
_GZIP_CHUNK = 1024 * 1024

_MESH_EXTENSIONS = {".stl", ".3mf", ".obj"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — a corrupt ledger is an empty ledger
        return default


def _write_json(path: Path, value: Any) -> None:
    _TWIN_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, indent=1), encoding="utf-8")
    tmp.replace(path)


def _slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", name or "default")[:64] or "default"


def _release(entries: list[Any], key: str, path: str) -> list[Any]:
    """*entries* with every row's *key* claim on *path* withdrawn.

    The file at *path* has just been rewritten, so no older row may still
    say it holds that row's slice.  A row left naming neither a G-code nor
    a wrap joins nothing, and is dropped.
    """
    kept: list[Any] = []
    for entry in entries:
        if isinstance(entry, dict) and entry.get(key) == path:
            entry = {**entry, key: None}
            if not entry.get("output") and not entry.get("wrapped"):
                continue
        kept.append(entry)
    return kept


# ---------------------------------------------------------------------------
# Chokepoint notes — called from slicer / wrapper / start_print
# ---------------------------------------------------------------------------


def note_sliced(input_path: str, output_path: str, *, source: str | None = None) -> None:
    """Remember that ``input_path`` was just sliced to ``output_path``.

    Paths only — nothing is copied until a print actually starts, so a
    slice that never prints costs a ledger line, not a file copy.

    ``input`` is the mesh the slice is drawn as, and every reader of this
    ledger draws it.  For a STEP file that is Kiln's mesh of it, and
    ``source`` keeps the file the slicer actually read.

    Every file path belongs to the newest row that wrote it.  The slicer
    writes a model to a path fixed by its name (``kiln_sliced/<stem>.gcode``
    unless a door names another), so this slice has just overwritten the
    G-code any older row for the same path describes.  That row gives up
    its G-code and keeps its wrap, whose file still holds its slice, or
    leaves the ledger when it has none.  Kept whole, such rows claimed
    toolpaths their files no longer held and each still cost a slot: a
    few paths sliced many times over would push every other slice out of
    the ledger.
    """
    try:
        entries = _read_json(_SLICES_FILE, [])
        if not isinstance(entries, list):
            entries = []
        output_abs = os.path.abspath(output_path)
        entries = _release(entries, "output", output_abs)
        entry: dict[str, Any] = {
            "input": os.path.abspath(input_path),
            "output": output_abs,
            "wrapped": None,
            "at": _now_iso(),
        }
        if source:
            entry["source"] = os.path.abspath(source)
        entries.append(entry)
        _write_json(_SLICES_FILE, entries[-_MAX_SLICE_ENTRIES:])
    except Exception:  # noqa: BLE001 — bookkeeping never blocks a slice
        logger.debug("monitor_twin.note_sliced failed", exc_info=True)


def note_wrapped(gcode_path: str, wrapped_path: str) -> None:
    """Remember that ``gcode_path`` was wrapped into ``wrapped_path``.

    The printer-side name will be the WRAP's basename; the layer viewer
    wants the raw G-code inside — this line keeps the two joined.  The wrap
    file has just been rewritten, so an older row claiming the same path
    gives it up (see :func:`note_sliced`).
    """
    try:
        gcode_abs = os.path.abspath(gcode_path)
        wrapped_abs = os.path.abspath(wrapped_path)
        entries = _read_json(_SLICES_FILE, [])
        if not isinstance(entries, list):
            return
        kept = _release(entries, "wrapped", wrapped_abs)
        changed = kept != entries
        # The NEWEST row for this G-code, only: an older row is an older
        # slice that happened to write the same path, and stamping it too
        # would let a stale wrap claim a G-code it never contained.
        for entry in reversed(kept):
            if isinstance(entry, dict) and entry.get("output") == gcode_abs:
                entry["wrapped"] = wrapped_abs
                changed = True
                break
        if changed:
            _write_json(_SLICES_FILE, kept)
    except Exception:  # noqa: BLE001 — bookkeeping never blocks a wrap
        logger.debug("monitor_twin.note_wrapped failed", exc_info=True)
    # The package is a print of the part its G-code is (kiln.print_lineage);
    # here, because both wrap doors already report to this function.
    try:
        from kiln.print_lineage import note_wrapped as _lineage_wrapped

        _lineage_wrapped(gcode_path, wrapped_path)
    except Exception:  # noqa: BLE001 — bookkeeping never blocks a wrap
        logger.debug("wrap lineage note failed", exc_info=True)


def note_uploaded(local_path: str, printer_side_name: str) -> None:
    """Remember the name a printer keeps an uploaded G-code or wrap under,
    when it is not the file's own name.

    A USB printer writes the file to its SD card under a name of its own
    (capitals, and eight letters with a three-letter ending when the name
    is longer), and is told to start it by that name; this line joins that
    name back to the slice the file holds, as :func:`note_wrapped` joins a
    wrap.  Only the newest row holding *local_path* is stamped.  The card
    holds one file under each name, so the name is taken off every other
    row that carried it, even when no row holds *local_path*: two long
    names that shorten alike never join one card file to two slices.
    Never raises.
    """
    try:
        name = os.path.basename(str(printer_side_name or ""))
        local_abs = os.path.abspath(local_path)
        if not name or name == os.path.basename(local_abs):
            return
        entries = _read_json(_SLICES_FILE, [])
        if not isinstance(entries, list):
            return
        stamped = changed = False
        for entry in reversed(entries):
            if not isinstance(entry, dict):
                continue
            if not stamped and local_abs in (entry.get("output"), entry.get("wrapped")):
                entry["uploaded"] = name
                stamped = changed = True
            elif entry.get("uploaded") == name:
                del entry["uploaded"]
                changed = True
        if changed:
            _write_json(_SLICES_FILE, entries)
    except Exception:  # noqa: BLE001 — bookkeeping never blocks an upload
        logger.debug("monitor_twin.note_uploaded failed", exc_info=True)


def note_finished(source_sha256: str, copy_sha256: str) -> None:
    """Record that Kiln finished the file whose bytes have *source_sha256*
    into a copy whose bytes have *copy_sha256*: comment lines for the
    printer's screen added, every other line unchanged.  Both are whole
    SHA-256 fingerprints; anything else is not recorded.  Never raises."""
    source, made = str(source_sha256 or "").lower(), str(copy_sha256 or "").lower()
    if not (_FULL_SHA256.fullmatch(source) and _FULL_SHA256.fullmatch(made)):
        return
    try:
        entries = _read_json(_FINISHED_FILE, [])
        entries = [e for e in entries if isinstance(e, dict) and (e.get("source"), e.get("copy")) != (source, made)]
        entries.append({"source": source, "copy": made, "at": _now_iso()})
        _write_json(_FINISHED_FILE, entries[-_MAX_FINISHED_ENTRIES:])
    except Exception:  # noqa: BLE001 — bookkeeping never blocks a print file
        logger.debug("monitor_twin.note_finished failed", exc_info=True)


def finished_from(copy_sha256: str) -> list[str]:
    """The whole SHA-256 of each file Kiln recorded finishing into the copy
    whose bytes have *copy_sha256* (:func:`note_finished`), newest first.
    Only a whole fingerprint matches.  Never raises."""
    made = str(copy_sha256 or "").lower()
    if not _FULL_SHA256.fullmatch(made):
        return []
    try:
        entries = _read_json(_FINISHED_FILE, [])
        return [
            str(e["source"]) for e in reversed(entries if isinstance(entries, list) else [])
            if isinstance(e, dict) and e.get("copy") == made and _FULL_SHA256.fullmatch(str(e.get("source") or ""))
        ]
    except Exception:  # noqa: BLE001 — an unread record names nothing
        logger.debug("monitor_twin.finished_from failed", exc_info=True)
        return []


def sliced_entry_for(file_name: str) -> dict[str, Any] | None:
    """The ledger line whose G-code or wrap IS the printer-side *file_name*.

    An exact basename join against what the slicer wrote (``output``), what
    the wrapper wrote (``wrapped``), or the name a printer keeps an upload
    under when it is not the file's own (``uploaded``,
    :func:`note_uploaded`); newest wins among exact twins.
    The one join for everything that needs the local file behind a
    printer-side name -- the Monitor's twin and the plate record alike.
    ``output`` is ``None`` on a wrap whose G-code a later slice wrote over:
    the wrap still names the mesh it came from.  ``None`` when Kiln did not
    slice it.  Never raises.
    """
    try:
        base = os.path.basename(str(file_name or ""))
        entries = _read_json(_SLICES_FILE, [])
        if base and isinstance(entries, list):
            for entry in reversed(entries):
                if not isinstance(entry, dict):
                    continue
                out = os.path.basename(str(entry.get("output") or ""))
                wrapped = os.path.basename(str(entry.get("wrapped") or ""))
                uploaded = os.path.basename(str(entry.get("uploaded") or ""))
                if base in (out, wrapped, uploaded):
                    return entry
    except Exception:  # noqa: BLE001 — a ledger miss is not a failure
        logger.debug("monitor_twin.sliced_entry_for failed", exc_info=True)
    return None


def printed_files_for(file_name: str | None) -> dict[str, Any] | None:
    """The local files behind a printer-side *file_name*, or ``None``.

    ``{"gcode": path, "models": [path, ...]}`` -- the G-code Kiln sliced and
    the models it came from, most faithful first (the 3MF the G-code was
    wrapped into, then the model that was sliced).  The slice ledger answers
    first (:func:`sliced_entry_for`); failing that, the copies
    :func:`note_print_started` retained when a print of this same file
    started -- the ledger keeps only the last few slices, and the print
    standing on a plate is usually older than that.  A ledger file written
    after that print started is a later slice under the same name, never
    the print on the plate: the kept copy answers, or nothing does.  The one
    join for "what
    is this print": the placement verdict reads the G-code here and the stage
    draws the model from here, so the two can never disagree about which
    files a print on the plate came from.  Every path returned exists.
    Never raises.
    """
    try:
        base = os.path.basename(str(file_name or ""))
        if not base:
            return None
        active = _read_json(_ACTIVE_FILE, {})
        records = [r for r in active.values() if isinstance(r, dict)] if isinstance(active, dict) else []
        started = next(
            (
                r
                for r in sorted(records, key=lambda r: str(r.get("started_at") or ""), reverse=True)
                if os.path.basename(str(r.get("file_name") or "")) == base
            ),
            None,
        )
        since = _epoch(started.get("started_at")) if started else None
        entry = sliced_entry_for(base)
        if isinstance(entry, dict):
            gcode = entry.get("output")
            # A file written after this print started is a later slice under
            # the same name, not the print on the plate: the copy kept at the
            # start answers instead.
            if isinstance(gcode, str) and os.path.isfile(gcode) and not _written_after(gcode, since):
                models = [
                    m
                    for m in (entry.get("wrapped"), entry.get("input"))
                    if isinstance(m, str) and m and os.path.isfile(m) and not _written_after(m, since)
                ]
                return {"gcode": gcode, "models": models}
        if started is not None:
            gcode = started.get("gcode")
            if isinstance(gcode, str) and os.path.isfile(gcode):
                mesh = started.get("mesh")
                return {"gcode": gcode, "models": [mesh] if isinstance(mesh, str) and os.path.isfile(mesh) else []}
    except Exception:  # noqa: BLE001 -- a miss is "Kiln has no files", never a fault
        logger.debug("monitor_twin.printed_files_for failed", exc_info=True)
    return None


def _sha256(path: Path | str) -> str | None:
    """The SHA-256 of the file at *path*, or ``None`` when it cannot be read."""
    import hashlib

    try:
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(_GZIP_CHUNK), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _sent_is_this_slice(entry: dict[str, Any], base: str, sent_sha256: str) -> bool:
    """Whether the printer-side *base* is, by the bytes Kiln sent under it,
    the slice *entry* names: its G-code, or its wrap when the wrap is not
    older than the G-code it holds."""
    output = str(entry.get("output") or "")
    wrapped = str(entry.get("wrapped") or "")
    if output and os.path.basename(output) == base:
        printer_copy = output
    elif wrapped and os.path.basename(wrapped) == base:
        try:
            if not output or os.path.getmtime(output) > os.path.getmtime(wrapped) + 1.0:
                return False
        except OSError:
            return False
        printer_copy = wrapped
    else:
        return False
    return _sha256(printer_copy) == sent_sha256


def active_records() -> list[dict[str, Any]]:
    """Every retained print-start record, newest first.  Never raises."""
    active = _read_json(_ACTIVE_FILE, {})
    if not isinstance(active, dict):
        return []
    records = [r for r in active.values() if isinstance(r, dict)]
    return sorted(records, key=lambda r: str(r.get("started_at") or ""), reverse=True)


def _epoch(stamp: Any) -> float | None:
    """An ISO start stamp as epoch seconds, or ``None``."""
    try:
        return datetime.fromisoformat(str(stamp)).timestamp() if stamp else None
    except (TypeError, ValueError):
        return None


def _written_after(path: str, since: float | None) -> bool:
    """Whether *path* was written after *since* (a second's slack for the
    filesystem's clock).  ``False`` when there is nothing to compare."""
    if since is None:
        return False
    try:
        return os.path.getmtime(path) > since + 1.0
    except OSError:
        return False


def note_print_started(
    printer_name: str,
    file_name: str,
    *,
    machine: str = "",
    sent_sha256: str | None = None,
    continues: tuple[str, str] | None = None,
    printer_model: str | None = None,
    kept: str | None = None,
) -> None:
    """A print just started: join the printer-side name to the sliced pair
    and retain copies of the toolpath (+ mesh) for the Monitor's twin.

    Called from the one success block every print passes through.  The
    active record is per printer and OVERWRITES the previous job's — and
    when the join finds nothing (a file Kiln didn't slice this session),
    the record still lands, carrying no toolpath, so a stale twin from an
    earlier job can never decorate a new one.

    The record also names the *machine* (its fingerprint) and the SHA-256 of
    the retained toolpath: Kiln's own record of which bytes this job prints,
    which is the only source a resume of it may be built from
    (:func:`kiln.resume_provenance.recorded_job_source`).  The hash is kept
    only when the file the printer-side name stands for (the slice, or its
    wrap when the wrap is not older than the slice) is, byte for byte, what
    Kiln sent under that name (*sent_sha256*); otherwise the job is not
    known to be that slice, and nothing can be resumed from it.

    *continues* is given when the file being started is one Kiln made to
    carry on the print already on this printer: ``(path of that file on this
    machine, SHA-256 of the print's file it was made from)``.  When the
    record held for this printer is of that very print, its toolpath is kept
    beside the new one as ``original`` and its model stays, so the Monitor
    can show the whole print.  A print carried on a second time keeps no
    original: the record holds the file being printed alone.

    The record also keeps the printer's model as it is at the start
    (``printer_model``: the one the caller passes, else the one the
    printer's setup states; ``None`` when neither says), so
    "which kind of printer is this print on" is answered by the record
    itself after the printer is renamed, set up again or removed.  A print
    carried on keeps the model its record already held.

    *kept* is ``"none"`` for a print the person asked not to keep
    (:mod:`kiln.print_keeping`): the record is the running print's safety
    record and is deleted when the print ends (:func:`forget_print`).
    """
    try:
        base = os.path.basename(str(file_name or ""))
        match = sliced_entry_for(file_name)

        slug = _slug(printer_name)
        carried = _carry_original(slug, continues)
        record: dict[str, Any] = {
            "file_name": base,
            "printer_name": printer_name or "default",
            "machine": str(machine or ""),
            "printer_model": _model_at_start(printer_name, slug, continues, printer_model),
            "started_at": _now_iso(),
            "gcode": None,
            "gcode_sha256": None,
            "mesh": None,
        }
        if kept:
            record["kept"] = str(kept)

        if match is not None:
            src_gcode = str(match.get("output") or "")
            if (
                src_gcode
                and os.path.isfile(src_gcode)
                and os.path.getsize(src_gcode) <= _MAX_GCODE_BYTES
            ):
                _TWIN_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
                dst_gcode = _TWIN_DIR / f"{slug}-current.gcode"
                shutil.copy2(src_gcode, dst_gcode)
                record["gcode"] = str(dst_gcode)
                if sent_sha256 and _sent_is_this_slice(match, base, sent_sha256):
                    record["gcode_sha256"] = _sha256(dst_gcode)
            src_mesh = str(match.get("input") or "")
            ext = os.path.splitext(src_mesh)[1].lower()
            if (
                record["gcode"] is not None
                and src_mesh
                and ext in _MESH_EXTENSIONS
                and os.path.isfile(src_mesh)
                and os.path.getsize(src_mesh) <= _MAX_MESH_BYTES
            ):
                dst_mesh = _TWIN_DIR / f"{slug}-mesh{ext}"
                # A stale mesh from the previous job must not survive a
                # gcode-only retention under a different extension.
                for old in _TWIN_DIR.glob(f"{slug}-mesh.*"):
                    old.unlink(missing_ok=True)
                shutil.copy2(src_mesh, dst_mesh)
                record["mesh"] = str(dst_mesh)

        if carried is not None and continues is not None:
            made = str(continues[0] or "")
            if (
                record["gcode"] is None
                and made.lower().endswith((".gcode", ".gco", ".g"))
                and os.path.isfile(made)
                and os.path.getsize(made) <= _MAX_GCODE_BYTES
            ):
                dst_gcode = _TWIN_DIR / f"{slug}-current.gcode"
                shutil.copy2(made, dst_gcode)
                record["gcode"] = str(dst_gcode)
            if record["gcode"] is not None:
                record["original"] = carried["original"]
                if record["mesh"] is None:
                    record["mesh"] = carried["mesh"]
        if not record.get("original"):
            (_TWIN_DIR / f"{slug}-original.gcode").unlink(missing_ok=True)

        active = _read_json(_ACTIVE_FILE, {})
        if not isinstance(active, dict):
            active = {}
        active[slug] = record
        _write_json(_ACTIVE_FILE, active)
    except Exception:  # noqa: BLE001 — retention never blocks a print
        logger.debug("monitor_twin.note_print_started failed", exc_info=True)


def _model_at_start(
    printer_name: str, slug: str, continues: tuple[str, str] | None, stated: str | None = None,
) -> str | None:
    """The model of *printer_name* for a print starting now.  A print that
    carries on the one already held for this printer keeps that record's
    model; otherwise it is the model the caller *stated*, else the one the
    printer's setup states."""
    if continues and continues[1]:
        active = _read_json(_ACTIVE_FILE, {})
        held = active.get(slug) if isinstance(active, dict) else None
        kept = str(held.get("printer_model") or "").strip() if isinstance(held, dict) else ""
        if kept:
            return kept
    if str(stated or "").strip():
        return str(stated).strip()
    try:
        from kiln.printer_model_resolver import resolve_printer_model_for

        named = None if (printer_name or "default") == "default" else printer_name
        return str(resolve_printer_model_for(named) or "").strip() or None
    except Exception:  # noqa: BLE001 — an unreadable setup states no model
        return None


def _carry_original(slug: str, continues: tuple[str, str] | None) -> dict[str, Any] | None:
    """Set aside the toolpath of the print the record for *slug* holds, when
    *continues* says the file being started carries that very print on.

    Returns ``{"original": path, "mesh": path or None}``, or ``None`` when
    there is nothing to carry: no such claim, no record, a record of another
    print, or a record that is itself a print carried on.
    """
    if not continues or not continues[1]:
        return None
    active = _read_json(_ACTIVE_FILE, {})
    held = active.get(slug) if isinstance(active, dict) else None
    if not isinstance(held, dict) or held.get("original"):
        return None
    kept = str(held.get("gcode") or "")
    if not kept or not os.path.isfile(kept) or _sha256(kept) != continues[1]:
        return None
    original = _TWIN_DIR / f"{slug}-original.gcode"
    shutil.copy2(kept, original)
    mesh = str(held.get("mesh") or "")
    return {"original": str(original), "mesh": mesh if mesh and os.path.isfile(mesh) else None}


# ---------------------------------------------------------------------------
# Reads + publish
# ---------------------------------------------------------------------------


def sliced_output_for(mesh_path: str | os.PathLike[str] | None) -> str | None:
    """The G-code this machine sliced FROM ``mesh_path``, if it still exists.

    The 3D stage's door to slicer-added geometry (``kiln.slicer_geometry``):
    a skirt or a prime tower only exists in a slice, and this ledger is the
    one place that knows which slice belongs to which mesh.  Same exact
    join as every other read here — the mesh the slice is drawn as, the
    STEP file the slicer read when that mesh is Kiln's mesh of it, or the
    retained twin copy ``note_print_started`` made — never a stem match
    against whatever happens to sit in the output directory.

    A slice OLDER than the mesh is not a slice of this mesh: a file edited
    in place after slicing keeps its path and loses its G-code.  Newest
    surviving entry wins.  Never raises.
    """
    try:
        if not mesh_path:
            return None
        target = os.path.abspath(str(mesh_path))
        if not os.path.isfile(target):
            return None
        mesh_mtime = os.path.getmtime(target)

        def _fresh(gcode: Any) -> str | None:
            if not gcode or not os.path.isfile(str(gcode)):
                return None
            if os.path.getmtime(str(gcode)) + 1.0 < mesh_mtime:
                return None
            return str(gcode)

        active = _read_json(_ACTIVE_FILE, {})
        if isinstance(active, dict):
            for rec in active.values():
                if isinstance(rec, dict) and rec.get("mesh") == target:
                    found = _fresh(rec.get("gcode"))
                    if found:
                        return found
        entries = _read_json(_SLICES_FILE, [])
        if isinstance(entries, list):
            for entry in reversed(entries):
                if not isinstance(entry, dict):
                    continue
                if target in (entry.get("input"), entry.get("source")):
                    found = _fresh(entry.get("output"))
                    if found:
                        return found
                elif entry.get("wrapped") == target:
                    # The file IS the wrap of a slice: its G-code is inside
                    # it and older than it by construction — so a G-code
                    # NEWER than the wrap is a re-slice the wrap never
                    # contained (the re-wrap failed), and is not its slice.
                    gcode = entry.get("output")
                    if (
                        gcode and os.path.isfile(str(gcode))
                        and os.path.getmtime(str(gcode)) <= mesh_mtime + 1.0
                    ):
                        return str(gcode)
    except Exception:  # noqa: BLE001 — a missing twin is not a failure
        logger.debug("monitor_twin.sliced_output_for failed", exc_info=True)
    return None


def rename_printer(old_name: str, new_name: str) -> bool:
    """Move the retained record for *old_name* under *new_name*: the
    ``active.json`` entry, the copied toolpath and mesh beside it.  ``True``
    when a record moved.  A record already under *new_name* is left alone
    and nothing moves (``ValueError``)."""
    if not old_name or not new_name or old_name == new_name:
        raise ValueError("a rename needs two different names")
    old_slug, new_slug = _slug(old_name), _slug(new_name)
    active = _read_json(_ACTIVE_FILE, {})
    if not isinstance(active, dict) or old_slug not in active:
        return False
    if new_slug == old_slug:
        # The same files; only the name the record says changes.
        if isinstance(active[old_slug], dict):
            active[old_slug]["printer_name"] = new_name
            _write_json(_ACTIVE_FILE, active)
        return True
    if new_slug in active:
        raise ValueError(f"a retained print already sits under {new_name!r}")
    record = active.pop(old_slug)
    if isinstance(record, dict):
        record["printer_name"] = new_name
        for key in ("gcode", "mesh", "original"):
            path = record.get(key)
            if isinstance(path, str) and path and os.path.isfile(path):
                target = _TWIN_DIR / os.path.basename(path).replace(f"{old_slug}-", f"{new_slug}-", 1)
                os.replace(path, target)
                record[key] = str(target)
    active[new_slug] = record
    _write_json(_ACTIVE_FILE, active)
    return True


def forget_print(printer_name: str) -> bool:
    """Delete the start record held for *printer_name*, the toolpath, model
    and original kept beside it, and every slice-ledger row that names one
    of the print's files.  ``True`` when a record was deleted.  Never raises.

    For a print the person asked not to keep, once it ends: nothing of it
    stays on this computer (:func:`kiln.print_keeping.print_ended`).
    """
    try:
        slug = _slug(printer_name)
        active = _read_json(_ACTIVE_FILE, {})
        if not isinstance(active, dict) or slug not in active:
            return False
        record = active.pop(slug)
        _write_json(_ACTIVE_FILE, active)
        names: set[str] = set()
        if isinstance(record, dict):
            if record.get("file_name"):
                names.add(os.path.basename(str(record["file_name"])))
            from kiln.print_keeping import remove_kilns_own

            for key in ("gcode", "mesh", "original"):
                # Only Kiln's own copies beside the record, never a file elsewhere.
                remove_kilns_own(record.get(key), (str(_TWIN_DIR),))
        for old in _TWIN_DIR.glob(f"{slug}-*"):
            old.unlink(missing_ok=True)
        entries = _read_json(_SLICES_FILE, [])
        if isinstance(entries, list) and names:
            def _names(entry: dict[str, Any]) -> set[str]:
                return {
                    os.path.basename(str(entry.get(k)))
                    for k in ("output", "wrapped")
                    if entry.get(k)
                }

            kept_entries = [
                e for e in entries
                if not (isinstance(e, dict) and _names(e) & names)
            ]
            if len(kept_entries) != len(entries):
                _write_json(_SLICES_FILE, kept_entries)
        return True
    except Exception:  # noqa: BLE001 -- a cleanup never raises into a status read
        logger.debug("monitor_twin.forget_print failed", exc_info=True)
        return False


def active_twin(printer_name: str | None = None) -> dict[str, Any] | None:
    """The retained record for ``printer_name``, or — unnamed — the record
    of the print that started most recently.  ``None`` when nothing is
    retained.

    Most-recent is a fact from our own ledger, not a guess: every record
    was stamped by the ``start_print`` chokepoint, so the newest one IS the
    machine's latest print start.  The unnamed call exists because the
    Monitor watches "the default printer" without knowing its registry
    name; refusing whenever a second printer had EVER printed (the old
    exactly-one rule) turned owning two machines into a dead twin.  When
    the caller does name a printer, only that printer's record answers.
    """
    active = _read_json(_ACTIVE_FILE, {})
    if not isinstance(active, dict) or not active:
        return None
    if printer_name:
        rec = active.get(_slug(printer_name))
        return rec if isinstance(rec, dict) else None
    records = [r for r in active.values() if isinstance(r, dict)]
    if not records:
        return None
    return max(records, key=lambda r: str(r.get("started_at") or ""))


def _default_api_url() -> str:
    return os.environ.get("KILN_API_URL", "https://api.kiln3d.com").rstrip("/")


def _multipart(fields: list[tuple[str, str, bytes, str]]) -> tuple[bytes, str]:
    """Encode ``(name, filename, payload, content_type)`` parts; filename
    ``""`` means a plain form field."""
    boundary = f"kiln-twin-{uuid.uuid4().hex}"
    out = io.BytesIO()
    for name, filename, payload, content_type in fields:
        out.write(f"--{boundary}\r\n".encode())
        if filename:
            out.write(
                f'Content-Disposition: form-data; name="{name}"; '
                f'filename="{filename}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n".encode()
            )
        else:
            out.write(
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
            )
        out.write(payload)
        out.write(b"\r\n")
    out.write(f"--{boundary}--\r\n".encode())
    return out.getvalue(), f"multipart/form-data; boundary={boundary}"


def publish(printer_name: str | None = None) -> dict[str, Any]:
    """Upload the active print's retained toolpath (+ mesh) to the caller's
    own Kiln account and return the artifact token the browser fetches.

    The web Monitor calls this through the bridge relay when it is watching
    a live print and has no toolpath yet.  Refusals are structured and
    honest — every ``success: False`` carries a ``code`` and a sentence a
    person can act on.  Network cost is paid only when someone is watching;
    nothing here runs ambiently.
    """
    rec = active_twin(printer_name)
    if rec is not None:
        from kiln import print_keeping

        if not print_keeping.may_leave(printer_name=rec.get("printer_name"), file_name=rec.get("file_name")):
            return {
                "success": False,
                "code": "PRINT_NOT_SENT",
                "message": "This print is not kept in your Kiln account, so its toolpath stays on this computer.",
            }
    if rec is None:
        return {
            "success": False,
            "code": "NO_ACTIVE_TWIN",
            "message": (
                "No retained print on this machine yet — the twin is "
                "recorded when Kiln starts a print."
            ),
        }
    gcode_path = rec.get("gcode")
    if not gcode_path or not os.path.isfile(str(gcode_path)):
        return {
            "success": False,
            "code": "TWIN_NOT_RETAINED",
            "file_name": rec.get("file_name"),
            "message": (
                "This print's sliced file wasn't retained — it was not "
                "sliced by Kiln on this machine (a pre-sliced upload, or a "
                "job started at the printer)."
            ),
        }

    try:
        from kiln.auth_session import resolve_api_bearer

        bearer = resolve_api_bearer()
        if not bearer.token:
            return {
                "success": False,
                "code": "SIGN_IN_REQUIRED",
                "message": (
                    "Publishing the print twin needs your Kiln sign-in — "
                    f"run `{kiln_command('signin')}` on this machine."
                ),
            }

        # Stream-compress: a retained toolpath can be hundreds of MB and
        # loading it whole just to gzip it would spike RAM by that much on
        # the user's machine.  The cap is enforced DURING compression, so
        # an oversized file stops early instead of compressing to the end
        # and then being refused.
        buf = io.BytesIO()
        too_large = False
        with open(str(gcode_path), "rb") as src, gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=6) as zf:
            while True:
                chunk = src.read(_GZIP_CHUNK)
                if not chunk:
                    break
                zf.write(chunk)
                if buf.tell() > _MAX_GCODE_GZ_UPLOAD:
                    too_large = True
                    break
        gz = buf.getvalue()
        if too_large or len(gz) > _MAX_GCODE_GZ_UPLOAD:
            return {
                "success": False,
                "code": "TWIN_TOO_LARGE",
                "message": "This print's toolpath is too large to publish.",
            }

        fields: list[tuple[str, str, bytes, str]] = [
            ("gcode", "toolpath.gcode.gz", gz, "application/gzip"),
            (
                "file_name",
                "",
                str(rec.get("file_name") or "").encode(),
                "",
            ),
        ]
        original_path = rec.get("original")
        if original_path and os.path.isfile(str(original_path)):
            # The print this one carries on, when it fits: without it the
            # Monitor shows the file being printed alone.
            whole = io.BytesIO()
            with (
                open(str(original_path), "rb") as src,
                gzip.GzipFile(fileobj=whole, mode="wb", compresslevel=6) as zf,
            ):
                while chunk := src.read(_GZIP_CHUNK):
                    zf.write(chunk)
                    if whole.tell() + len(gz) > _MAX_GCODE_GZ_UPLOAD:
                        break
            if whole.tell() + len(gz) <= _MAX_GCODE_GZ_UPLOAD:
                fields.append(("original_gcode", "original.gcode.gz", whole.getvalue(), "application/gzip"))
        mesh_path = rec.get("mesh")
        if mesh_path and os.path.isfile(str(mesh_path)):
            mesh_name = os.path.basename(str(mesh_path))
            fields.insert(
                1,
                ("mesh", mesh_name, Path(str(mesh_path)).read_bytes(),
                 "application/octet-stream"),
            )

        body, content_type = _multipart(fields)
        import urllib.request

        request = urllib.request.Request(
            f"{_default_api_url()}/api/print-twin",
            data=body,
            headers=client_headers({
                "Authorization": f"Bearer {bearer.token}",
                "Content-Type": content_type,
            }),
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=120) as resp:  # noqa: S310
            answer = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 — a publish failure is an answer, not a crash
        logger.info("monitor_twin.publish failed: %s", exc)
        return {
            "success": False,
            "code": "PUBLISH_FAILED",
            "message": f"Kiln couldn't publish the print twin: {_plain_words.said(exc)}.",
            **_plain_words.detail_field(exc),
        }

    if answer.get("status") != "success":
        from kiln.served_answer import read_refusal

        return {
            "success": False,
            "code": str(answer.get("code") or "PUBLISH_FAILED"),
            "message": read_refusal(answer).words("The server refused the twin."),
        }
    return {
        "success": True,
        "artifact_token": answer.get("artifact_token"),
        "stl_url": answer.get("stl_url"),
        "gcode_url": answer.get("gcode_url"),
        "original_gcode_url": answer.get("original_gcode_url"),
        "format": answer.get("format"),
        "expires_in": answer.get("expires_in"),
        "file_name": rec.get("file_name"),
    }
