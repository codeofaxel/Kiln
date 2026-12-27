"""Which part a print file is a print of, kept from the slice to the print.

Contract
--------
* :func:`record_slice` is called once per successful slice, at the slice
  runners' shared tail (``kiln.slicer._record_slice``).  It writes one short
  comment line at the END of the sliced G-code (the stamp) and keeps one
  record on this computer: the stamp's id, the sliced file's name and content
  hash, the model's content hash and one-way shape signatures, and what the
  sliced file itself states (material, layer height, temperatures, printer
  profile, size).  A model that is a copy Kiln made during the same call
  and that only moved or converted a part also keeps that part's content
  hash.
* :func:`note_wrapped` is called where a G-code is wrapped into a printer
  package, so the package's name and content hash join the same record.
* :func:`changed_here` stands around every step of Kiln's that writes into a
  print file in place (a note near its top, its preview, a stop for a filament
  change), so the bytes it ends up as join the record that held it.
* :func:`note_soft_nozzle` is called when the owner said to print an
  abrasive filament through a nozzle that is not wear-resistant, so the
  record keeps who said so, when, and which filament and nozzle.
* :func:`note_material_swap` is called when a print is sliced for a loaded
  plastic in place of the one asked for, so the record keeps both.
* :func:`resolve` is the ONE answer to "what is this print file a print of".
  It is called at the print-start chokepoint
  (``kiln.auto_record_hook.print_identity_at_start``, reached only from
  ``PrinterAdapter.start_print``) and by the contribution resolver
  (``kiln.community_autofire.geometric_signatures_for``).  It answers by the
  file's exact bytes: the slice whose record holds them, or holds the file
  Kiln made them from.  A file no record holds is answered ``no_model`` with
  what the file states, or ``unknown`` when it carries a stamp.  Only when the
  bytes are not known does the name answer, and ``matched_by`` says so: a name
  never makes a print one of a design
  (``kiln.auto_record_hook.print_identity_at_start``).
* :func:`models_of_sliced_file` and :func:`swap_stops_of` answer which model
  a print file was sliced from and how often it stops for a filament change,
  by the file's exact content alone, never by its stamp or its name.

Safety invariants
-----------------
* The stamp is a G-code comment appended after the slicer's last line.  It
  changes no command line of the file (pinned by
  ``tests/test_print_lineage.py``, which compares every non-comment line).
* What a file says of itself is not proof.  Anyone can copy the stamp into
  another file, so the stamp alone never answers, and nothing is written on a
  record for a file that only carries it.  Bytes join a record only when Kiln
  made them: the slice wrote them, or a step of Kiln's made them from a file
  that record holds.
* Nothing here raises into a slice or a print, and nothing here decides
  whether either happens.
* The record holds content hashes, signatures and figures: no path, so it
  cannot rot when a file moves.  File names are kept on this computer for
  the name join and are never part of anything sent.
* Unreadable, truncated or odd files yield ``None`` for the figure, never a
  guess and never a non-finite number.
* On Kiln's shared servers the store is neither read nor written.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import re
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from kiln import unread_records

logger = logging.getLogger(__name__)

#: Where a slice's record, and a design version's, keeps the person's own
#: speed ranges the slice was made with (:mod:`kiln.speed_by_height`).
SPEED_BY_HEIGHT_KEY = "speed_by_height"

#: The stamp line's key; the whole line is ``; kiln_lineage = <id>``.
STAMP_KEY = "kiln_lineage"
_STAMP = re.compile(r"^\s*;\s*kiln_lineage\s*=\s*([0-9a-f]{16})\s*$")
_ID = re.compile(r"^[0-9a-f]{16}$")

#: Records kept, oldest dropped first.
MAX_RECORDS = 2000
#: Print-start pins kept (printer-side name -> record id).
MAX_STARTS = 500

#: A print of a model Kiln sliced on this computer.
PART_SLICED_HERE = "sliced_here"
#: A print file on this disk that Kiln did not slice: no model behind it.
PART_NO_MODEL = "no_model"
#: A print file Kiln cannot see, or one that carries a stamp and that no
#: record holds; nothing is known about the part.
PART_UNKNOWN = "unknown"

#: Whether a shape signature found through a slice record may be handed to
#: the anonymous print-result sharing.  Off: the published privacy wording
#: for that sharing does not yet name the shape signature, and wording is
#: signed off before data flows.  The local record is unaffected.
SHARE_SLICE_SIGNATURES = False

#: How one file was made from others kept, newest last (:mod:`kiln.made_from`).
MAX_MADE = 4000
#: When the record of the models Kiln wrote became whole: every model a Kiln
#: call wrote since then has a line in ``made``.
MADE_SINCE_KEY = "made_complete_since"
#: The files one record names: the slice's own, then the newest.
MAX_FILES = 24
#: The most files looked at to find the slice a print file was made from.
_MAX_ASKED = 64


class _RecordLock:
    """Held from reading the record until it is written back, across this
    process's threads and every other Kiln process on the computer: two
    writers that each read the same record would drop one another's lines."""

    def __init__(self) -> None:
        self._within = threading.Lock()
        self._across: Any = None

    def __enter__(self) -> None:
        self._within.acquire()
        try:
            folder = store_path().parent
            if folder.is_dir():
                from kiln.file_lock import exclusive_file_lock

                stack = contextlib.ExitStack()
                stack.enter_context(exclusive_file_lock(stack.enter_context(
                    open(folder / f"{store_path().name}.lock", "a+b"))))
                self._across = stack
        except Exception:  # noqa: BLE001 -- the record is still kept, by this process alone
            logger.debug("slice record lock not taken", exc_info=True)

    def __exit__(self, *_exc: Any) -> None:
        across, self._across = self._across, None
        try:
            if across is not None:
                across.close()
        finally:
            self._within.release()


_lock = _RecordLock()
_workers: list[threading.Thread] = []


def store_path() -> Path:
    # Resolved at call time so a moved HOME (tests, sandboxes) is honored.
    return Path.home() / ".kiln" / "print_lineage.json"


def _hosted() -> bool:
    try:
        from kiln.runtime_env import is_hosted_multitenant

        return bool(is_hosted_multitenant())
    except Exception:  # noqa: BLE001 -- an unknown posture keeps no record
        return True


def _load() -> dict[str, Any]:
    try:
        data = json.loads(store_path().read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not a set of slice records")
    except (OSError, ValueError) as exc:
        unread_records.note("the slice records", exc)
        data = {}
    records = data.get("records")
    starts = data.get("starts")
    made = data.get("made")
    since = _number(data.get(MADE_SINCE_KEY))
    return {
        **({MADE_SINCE_KEY: since} if since is not None else {}),
        "records": [r for r in records if isinstance(r, dict)] if isinstance(records, list) else [],
        "starts": [s for s in starts if isinstance(s, dict)] if isinstance(starts, list) else [],
        "made": [m for m in made if isinstance(m, dict)] if isinstance(made, list) else [],
    }


def _save(data: dict[str, Any]) -> None:
    path = store_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    since = data.get(MADE_SINCE_KEY)
    if since is None:
        since = time.time()
    elif len(data["made"]) > MAX_MADE:
        # Lines are dropped below: the record is whole from the oldest one left.
        since = max(since, _number(data["made"][-MAX_MADE].get("at")) or time.time())
    data = {
        MADE_SINCE_KEY: since,
        "records": data["records"][-MAX_RECORDS:],
        "starts": data["starts"][-MAX_STARTS:],
        "made": data["made"][-MAX_MADE:],
    }
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, separators=(",", ":"))
        os.replace(tmp, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _sha256(path: str) -> str | None:
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _number(value: Any) -> float | None:
    """A finite number, or ``None``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


# ---------------------------------------------------------------------------
# What a print file states about itself
# ---------------------------------------------------------------------------


def stated_facts(path: str, plate_number: int | None = None) -> dict[str, Any]:
    """What the plate of the print file at *path* that prints says about itself.

    Read by the readers Kiln already has (``kiln.gcode_metadata`` for the
    slicer's own comments, ``kiln.printers.bed_fit`` for the size of the
    toolpath).  A sliced 3MF is read as plate *plate_number*; with no plate
    named, a 3MF of several plates states nothing
    (:func:`kiln.file_metadata.plate_of_print`).  Every figure is a finite
    number or ``None``; a word is a short string or ``None``.  Never raises.
    """
    facts: dict[str, Any] = {
        "material": None, "layer_height_mm": None, "nozzle_temp_c": None, "bed_temp_c": None,
        "printer_model": None, "slicer": None, "size_mm": None,
    }
    from kiln.file_metadata import plate_of_print

    plate = plate_of_print(path, plate_number)
    if plate is None:
        return facts
    try:
        from kiln.file_metadata import printed_gcode_lines
        from kiln.gcode_metadata import _extract_from_lines

        lines = printed_gcode_lines(path, plate)
        if lines:
            meta = _extract_from_lines(lines)
            for key, value in (("material", meta.material), ("printer_model", meta.printer_model), ("slicer", meta.slicer)):
                if isinstance(value, str) and value.strip():
                    facts[key] = value.strip()[:80]
            facts["layer_height_mm"] = _positive(meta.layer_height)
            facts["nozzle_temp_c"] = _positive(meta.tool_temp)
            facts["bed_temp_c"] = _positive(meta.bed_temp)
    except Exception:  # noqa: BLE001 -- a file that cannot be read states nothing
        logger.debug("print file's own figures not read", exc_info=True)
    try:
        facts["size_mm"] = _toolpath_size(path, plate)
    except Exception:  # noqa: BLE001
        logger.debug("print file's size not read", exc_info=True)
    return facts


def _positive(value: Any) -> float | None:
    value = _number(value)
    return round(value, 3) if value is not None and 0 < value < 1e5 else None


def _toolpath_size(path: str, plate_number: int = 1) -> dict[str, float] | None:
    """The print's extent as ``{"x", "y", "z"}`` in mm: the width and depth
    of its toolpath (``bed_fit``, only when the scan read the whole file)
    and its height (``plate_state.geometry_of``).  Each figure is present
    only when it was read and is finite."""
    from kiln.plate_state import geometry_of
    from kiln.printers import bed_fit

    out: dict[str, float] = {}
    box = (
        bed_fit.compute_3mf_bbox(path, plate_number=plate_number)
        if path.lower().endswith(".3mf")
        else bed_fit.compute_gcode_bbox(path)
    )
    if isinstance(box, dict) and not box.get("truncated"):
        for axis in ("x", "y"):
            low, high = _number(box.get(f"{axis}_min")), _number(box.get(f"{axis}_max"))
            if low is not None and high is not None and 0 < high - low < 1e5:
                out[axis] = round(high - low, 2)
    top = _number(geometry_of(path, plate_number=plate_number)[1])
    if top is not None and 0 < top < 1e5:
        out["z"] = round(top, 2)
    return out or None


# ---------------------------------------------------------------------------
# The stamp
# ---------------------------------------------------------------------------


def _stamp(gcode_path: str, lineage_id: str) -> bool:
    """Append the stamp line to *gcode_path*.  Only ever adds a comment."""
    try:
        with open(gcode_path, "rb+") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if size:
                fh.seek(size - 1)
                last = fh.read(1)
                fh.seek(0, os.SEEK_END)
            else:
                last = b"\n"
            line = f"; {STAMP_KEY} = {lineage_id}\n".encode("ascii")
            fh.write(line if last in (b"\n", b"\r") else b"\n" + line)
        return True
    except OSError:
        return False


def read_stamps(path: str) -> list[str]:
    """Every distinct stamp id in the print file at *path*, in file order.

    Reads the window every reader of a sliced file's own figures reads
    (``kiln.file_metadata.sliced_gcode_lines``), so a plain G-code and the
    plate inside a printer package are read alike.  Never raises.
    """
    return _stamps_of_print_file(path) or []


def _stamps_of_print_file(path: str, plate_number: int | None = None) -> list[str] | None:
    """The stamps in *path*, or ``None`` when it is not a file a printer
    prints (a model, a missing or unreadable file).  A sliced 3MF is read
    as plate *plate_number* (no stamps when it lacks that plate); with no
    plate named, every plate's, in plate order."""
    try:
        from kiln.file_metadata import every_plate_gcode_lines, printed_gcode_lines

        if not os.path.isfile(path):
            return None
        if plate_number is None:
            plates = every_plate_gcode_lines(path)
            if plates is None:
                return None
            lines = [line for plate in plates for line in plate]
        else:
            lines = printed_gcode_lines(path, plate_number)
            if lines is None:
                # A plate the archive lacks has no stamps; a model has none to read.
                return [] if every_plate_gcode_lines(path) is not None else None
        found: list[str] = []
        for line in lines:
            if STAMP_KEY not in line:
                continue
            match = _STAMP.match(line)
            if match and match.group(1) not in found:
                found.append(match.group(1))
        return found
    except Exception:  # noqa: BLE001 -- an unreadable file carries no stamp
        return None


# ---------------------------------------------------------------------------
# Written at the slice and the wrap
# ---------------------------------------------------------------------------


def forget_files(file_names: set[str] | list[str]) -> int:
    """Delete the slice records of the sliced files named in *file_names*
    (base names), and every print start that names one.  For a print the
    person asked not to keep, once it ends (:mod:`kiln.print_keeping`): the
    names are the ones its start record joined to it.  Returns how many
    records went.  Never raises."""
    names = {os.path.basename(str(n)) for n in file_names if n}
    if not names:
        return 0
    try:
        with _lock:
            data = _load()
            kept = [
                r for r in data["records"]
                if not ({str(f.get("name")) for f in r.get("files") or [] if isinstance(f, dict)} & names)
            ]
            gone = len(data["records"]) - len(kept)
            starts = [s for s in data["starts"] if s.get("name") not in names]
            if gone or len(starts) != len(data["starts"]):
                _save({**data, "records": kept, "starts": starts})
        return gone
    except Exception:  # noqa: BLE001
        logger.debug("slice records not forgotten", exc_info=True)
        return 0


def record_slice(
    model_path: str | None,
    output_path: str | None,
    *,
    profile: str | None = None,
    source_path: str | None = None,
) -> str | None:
    """A slice just wrote *output_path* from *model_path*: stamp it, keep it.

    *source_path* is the file the slicer read when it is not the mesh the
    slice is drawn as (a CAD file); its shape signature is left empty,
    because a signature of one conversion of it is not a signature of the
    part.  Returns the record's id, or ``None`` when nothing was kept.
    Never raises.
    """
    if not model_path or not output_path or _hosted():
        return None
    try:
        if not os.path.isfile(output_path):
            return None
        lineage_id = uuid.uuid4().hex[:16]
        stamped = _stamp(output_path, lineage_id)
        sliced_from = source_path or model_path
        model: dict[str, Any] = {"sha256": _sha256(sliced_from), "signature": "", "signature_v2": ""}
        part = _part_copied(sliced_from)
        if part:
            model["part_sha256"] = part
        else:
            # A plate or a merged model a tool built on its way to this
            # slice: made from the models that call was handed.
            from kiln.made_from import note_built_here

            note_built_here(sliced_from, model["sha256"])
        record: dict[str, Any] = {
            "id": lineage_id,
            "at": time.time(),
            "stamped": stamped,
            "files": [{"name": os.path.basename(output_path), "sha256": _sha256(output_path), "kind": "gcode"}],
            "model": model,
            "profile": Path(profile).stem[:64] if profile else None,
            "stated": stated_facts(output_path),
        }
        with _lock:
            data = _load()
            data["records"].append(record)
            _save(data)
        if not source_path:
            # The signatures read every triangle; the slice does not wait.
            worker = threading.Thread(
                target=_fill_signatures, args=(lineage_id, model_path), name="kiln-print-lineage", daemon=False,
            )
            _workers.append(worker)
            worker.start()
        return lineage_id
    except Exception:  # noqa: BLE001 -- a record never costs a slice
        logger.debug("slice lineage not recorded", exc_info=True)
        return None


def _part_copied(model_path: str) -> str | None:
    """The content hash of the part *model_path* is a copy of, when it is a
    copy Kiln made during this call that only moved or converted that part
    (:func:`kiln.print_signoff.approved_part`); else ``None``."""
    try:
        from kiln.print_signoff import approved_part

        part = approved_part(model_path)
        if not part or os.path.realpath(part) == os.path.realpath(model_path):
            return None
        return _sha256(part)
    except Exception:  # noqa: BLE001 -- a slice keeps its record without the part
        logger.debug("the part a copy was made from was not read", exc_info=True)
        return None


_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _sliced_records(file_sha256: str | None) -> list[dict[str, Any]]:
    """The records of a print file sliced on this computer whose bytes are
    exactly *file_sha256* (the G-code, or the package it was wrapped into),
    newest first; ``[]`` on Kiln's shared servers."""
    sha = str(file_sha256 or "").strip().lower()
    if not _SHA256.match(sha) or _hosted():
        return []
    with _lock:
        data = _load()
    return [
        record for record in reversed(data["records"])
        if any(isinstance(f, dict) and f.get("sha256") == sha for f in record.get("files", []))
    ]


def models_of_sliced_file(file_sha256: str | None) -> list[str]:
    """The content hashes of the model a print file was sliced from on this
    computer, for a file whose bytes are exactly *file_sha256*: the part a
    moved or converted copy was made from first, then the model the slicer
    read.  ``[]`` for a file this computer keeps no record of slicing, and
    on Kiln's shared servers.  Never raises."""
    try:
        for record in _sliced_records(file_sha256):
            found = _model_hashes(record)
            if found:
                return found
    except Exception:  # noqa: BLE001 -- an unreadable record names no model
        logger.debug("slice records not read", exc_info=True)
    return []


def _model_hashes(record: dict[str, Any]) -> list[str]:
    """The part a moved or converted copy was made from, then the model the
    slicer read, for the hashes *record* holds."""
    model = record.get("model") if isinstance(record.get("model"), dict) else {}
    return [h for h in (model.get("part_sha256"), model.get("sha256")) if isinstance(h, str) and _SHA256.match(h)]


def models_of(lineage_id: str | None) -> list[str]:
    """The same two hashes for the slice record a print's own row names
    (its ``lineage_id``).  ``[]`` when this computer keeps no such record,
    and on Kiln's shared servers.  Never raises."""
    if not isinstance(lineage_id, str) or not lineage_id or _hosted():
        return []
    try:
        with _lock:
            data = _load()
        return next((_model_hashes(r) for r in reversed(data["records"]) if r.get("id") == lineage_id), [])
    except Exception:  # noqa: BLE001 -- an unreadable record names no model
        logger.debug("slice records not read", exc_info=True)
        return []


def swap_stops_of(file_sha256: str | None) -> int | None:
    """How many times the print file whose bytes are exactly *file_sha256*
    stops for the person to change the filament, as the record of its slice
    on this computer keeps the stops it was sliced with; ``None`` for a file
    sliced with no stops or not sliced here.  Never raises."""
    try:
        for record in _sliced_records(file_sha256):
            swaps = record.get("color_swaps") if isinstance(record.get("color_swaps"), dict) else {}
            stops = swaps.get("stops") if swaps.get("asked") is True else None
            return len(stops) if isinstance(stops, list) and stops else None
    except Exception:  # noqa: BLE001 -- an unreadable record states no stops
        logger.debug("slice records not read", exc_info=True)
    return None


def note_sliced_with(output_path: str | None, sliced_with: dict[str, Any] | None) -> bool:
    """Keep, on the record of the sliced file at *output_path*, the slicer a
    slice for more than one nozzle was made with (its name and version, and
    the settings bundle its routines were read from): ``sliced_with`` on the
    record, and in every answer about a print of that file
    (:func:`resolve`).  ``False`` when the file has no record.  Never
    raises."""
    return _note_on_record(output_path, "sliced_with", sliced_with)


def note_one_nozzle(output_path: str | None, one_nozzle: dict[str, Any] | None) -> bool:
    """Keep, on the record of the sliced file at *output_path*, that a print
    Kiln would slice for more than one nozzle was sliced for one, and whether
    its colors were lost (:mod:`kiln.maker_slicer_notes`): ``one_nozzle`` on
    the record and in every answer about a print of that file
    (:func:`resolve`).  ``False`` when the file has no record.  Never
    raises."""
    return _note_on_record(output_path, "one_nozzle", one_nozzle)


def note_speed_by_height(output_path: str | None, wish: dict[str, Any] | None) -> bool:
    """Keep, on the record of the sliced file at *output_path*, the person's
    own speed ranges the slice was made with and each range's outcome
    (:func:`kiln.speed_by_height.kept_form`): ``speed_by_height`` on the
    record.  ``False`` when the file has no record.  Never raises."""
    return _note_on_record(output_path, SPEED_BY_HEIGHT_KEY, wish)


def speed_by_height_of(path: str | None) -> dict[str, Any] | None:
    """The speed ranges Kiln's record says the sliced file at *path* was
    made with, or ``None``: for a file no record of this computer's holds,
    and one sliced with no ranges.  The answer is the record's, never the
    file's own words.  Never raises."""
    return _noted_on_record(path, SPEED_BY_HEIGHT_KEY)


def note_untried_changes(output_path: str | None) -> bool:
    """Keep, on the record of the sliced file at *output_path*, that it was
    sliced in several colors for a printer model whose color changes Kiln has
    not seen on a real one.  ``False`` when the file has no record.  Never
    raises."""
    return _note_on_record(output_path, "untried_changes", {"hardware_unverified": True})


def untried_changes(path: str | None) -> bool:
    """Whether Kiln's record says that of the print file at *path*
    (:func:`note_untried_changes`).  Never raises."""
    return _noted_on_record(path, "untried_changes") is not None


def note_material_swap(output_path: str | None, swap: dict[str, Any] | None) -> bool:
    """Keep, on the record of the sliced file at *output_path*, that it was
    sliced for one plastic in place of another (``asked``, ``used``):
    ``material_swap`` on the record and in every answer about a print of
    that file (:func:`resolve`).  ``False`` when the file has no record.
    Never raises."""
    return _note_on_record(output_path, "material_swap", swap)


def _note_on_record(output_path: str | None, key: str, value: dict[str, Any] | None) -> bool:
    return isinstance(value, dict) and _note_on_slice(
        _bytes_of(output_path), lambda record: record.update({key: dict(value)}),
    )


def _noted_on_record(path: str | None, key: str) -> dict[str, Any] | None:
    """What :func:`_note_on_record` kept under *key* for the print file at
    *path*; ``None`` when there is no record of it, or none of that."""
    sha = _bytes_of(path)
    if sha is None:
        return None
    try:
        with _lock:
            data = _load()
        record = _slice_of(data, sha)
        kept = record.get(key) if record is not None else None
        return dict(kept) if isinstance(kept, dict) else None
    except Exception:  # noqa: BLE001 -- an unreadable record states nothing
        logger.debug("%s not read from the slice's record", key, exc_info=True)
        return None


def _bytes_of(path: str | os.PathLike[str] | None) -> str | None:
    """The content hash the print file at *path* is known by; ``None`` when it
    cannot be read, and on Kiln's shared servers, which keep no record."""
    return _sha256(os.fspath(path)) if path and not _hosted() else None


def _note_on_slice(sha256: str | None, add: Callable[[dict[str, Any]], None]) -> bool:
    """Let *add* note something on the record of the slice whose print file has
    the bytes *sha256* (:func:`_slice_of`); whether there is one.  Never raises."""
    if sha256 is None:
        return False
    try:
        with _lock:
            data = _load()
            record = _slice_of(data, sha256)
            if record is None:
                return False
            add(record)
            _save(data)
            return True
    except Exception:  # noqa: BLE001 -- a record never costs a slice, a wrap or a print
        logger.debug("nothing written on the slice's record", exc_info=True)
        return False


def _fill_signatures(lineage_id: str, model_path: str) -> None:
    try:
        from kiln.community_autofire import signatures_of_model

        signature, signature_v2 = signatures_of_model(model_path)
        if not signature:
            return
        with _lock:
            data = _load()
            for record in data["records"]:
                if record.get("id") == lineage_id and isinstance(record.get("model"), dict):
                    record["model"]["signature"] = signature
                    record["model"]["signature_v2"] = signature_v2
                    _save(data)
                    break
    except Exception:  # noqa: BLE001
        logger.debug("slice lineage signatures not filled", exc_info=True)


def flush(timeout: float = 60.0) -> None:
    """Wait for signatures still being read (a caller about to read them)."""
    deadline = time.time() + timeout
    for worker in list(_workers):
        worker.join(max(0.0, deadline - time.time()))
        if not worker.is_alive():
            with contextlib.suppress(ValueError):
                _workers.remove(worker)


def _add_file(record: dict[str, Any], path: str | os.PathLike[str], sha256: str) -> None:
    """The print file at *path*, whose bytes are *sha256*, joins *record*."""
    name = os.path.basename(os.fspath(path))
    files = [f for f in record.get("files") or [] if isinstance(f, dict) and f.get("sha256") != sha256]
    files.append({"name": name, "sha256": sha256, "kind": "wrap" if name.lower().endswith(".3mf") else "gcode"})
    record["files"] = files[:1] + files[1:][-(MAX_FILES - 1):]


@contextlib.contextmanager
def changed_here(path: str | os.PathLike[str] | None) -> Iterator[None]:
    """Kiln writes into the print file at *path* inside this block.  When it
    is a slice going in, the bytes coming out join that slice's record; any
    other file is no slice for having been changed.  A block that raises
    adds nothing.  Never raises of its own."""
    before = _bytes_of(path)
    yield
    after = _bytes_of(path) if before else None
    if after and after != before:
        _note_on_slice(before, lambda record: _add_file(record, path, after))


def note_wrapped(gcode_path: str | None, wrapped_path: str | None) -> None:
    """*gcode_path* was wrapped into *wrapped_path*: the package joins the
    G-code's record under its own name and content hash.  Never raises."""
    wrapped = _bytes_of(wrapped_path)
    if wrapped:
        _note_on_slice(_bytes_of(gcode_path), lambda record: _add_file(record, wrapped_path, wrapped))


def note_soft_nozzle(gcode_path: str | None, block: dict[str, Any] | None) -> None:
    """The slice at *gcode_path* was made on the owner's say-so with an
    abrasive filament through a nozzle that is not wear-resistant: *block*
    (:meth:`kiln.slicer.SoftNozzleRun.confirmed`) joins its record, with the
    moment it was said.  A print of the file then answers it
    (:func:`resolve`'s ``soft_nozzle``).  Never raises."""
    if not gcode_path or not isinstance(block, dict) or _hosted():
        return
    try:
        kept = {
            "at": time.time(),
            "confirmed_by": "owner",
            "filaments": [
                {"filament": f.get("filament"), "material": str(f.get("material") or "")[:40]}
                for f in block.get("filaments") or () if isinstance(f, dict)
            ],
            "nozzles": [
                {"position": n.get("position"), "material": str(n.get("material") or "")[:40] or None}
                for n in block.get("nozzles") or () if isinstance(n, dict)
            ],
        }
        _note_on_record(gcode_path, "soft_nozzle", kept)
    except Exception:  # noqa: BLE001 -- a record never costs a slice
        logger.debug("soft-nozzle confirmation not recorded", exc_info=True)


# ---------------------------------------------------------------------------
# The one resolver
# ---------------------------------------------------------------------------


def _slice_of(
    data: dict[str, Any], sha256: str | None, asked: dict[str, dict[str, Any] | None] | None = None,
) -> dict[str, Any] | None:
    """The slice the print file with exactly the bytes *sha256* is, or
    ``None``: the ONE way a file is tied to a slice, whoever asks.

    A record answers for the files it names; two that name one file answer
    for neither.  A file none names is asked by what Kiln made it from: a
    copy finished for the printer's screen by the file it was finished from,
    and a file a tool wrote by the files that call was handed
    (:func:`_slice_behind`), unless it was written over the only one."""
    asked = {} if asked is None else asked
    if not sha256 or sha256 in asked or len(asked) >= _MAX_ASKED:
        return asked.get(sha256 or "")
    asked[sha256] = None  # a file made from itself says nothing
    held = [r for r in data["records"] if not r.get("kind") and _names(r, "sha256", sha256)]
    if held:
        found = held[0] if len(held) == 1 else None
    else:
        from kiln.monitor_twin import finished_from

        made = next((m for m in reversed(data["made"]) if m.get("sha") == sha256), {})
        sources = [] if made.get("over") else made.get("from") or []
        found = next((r for source in finished_from(sha256) if (r := _slice_of(data, source, asked))), None)
        found = found or _slice_behind(data, sources, asked)
    asked[sha256] = found
    return found


def _slice_behind(
    data: dict[str, Any], sources: list[str], asked: dict[str, dict[str, Any] | None] | None = None,
) -> dict[str, Any] | None:
    """The one slice every file of *sources* (content hashes) belongs to: a
    print file of it, or the model it was sliced from.  ``None`` when one of
    them is of another slice or of none."""
    asked = {} if asked is None else asked
    owners = {source: _slice_of(data, source, asked) for source in sources if isinstance(source, str)}
    record = next((r for r in owners.values() if r is not None), None)
    models = _model_hashes(record or {})
    return record if all(r is record or (r is None and source in models) for source, r in owners.items()) else None


def _names(record: dict[str, Any], key: str, value: str) -> bool:
    """Whether one of *record*'s files has *value* as its ``name`` or ``sha256``."""
    return any(isinstance(f, dict) and f.get(key) == value for f in record.get("files") or [])


def _answer(record: dict[str, Any], matched_by: str, sha256: str | None = None) -> dict[str, Any]:
    model = record.get("model") if isinstance(record.get("model"), dict) else {}
    kind = record.get("kind") or PART_SLICED_HERE
    return {
        "part": kind,
        "lineage_id": record.get("id"),
        "matched_by": matched_by,
        "file_sha256": sha256,
        "model_sha256": model.get("sha256") or None,
        "part_sha256": model.get("part_sha256") or None,
        "signature": model.get("signature") or "",
        "signature_v2": model.get("signature_v2") or "",
        "profile": record.get("profile"),
        "stated": record.get("stated") if isinstance(record.get("stated"), dict) else {},
        "soft_nozzle": record.get("soft_nozzle") if isinstance(record.get("soft_nozzle"), dict) else None,
        **({"sliced_with": record["sliced_with"]} if isinstance(record.get("sliced_with"), dict) else {}),
        **({"one_nozzle": record["one_nozzle"]} if isinstance(record.get("one_nozzle"), dict) else {}),
        **({"material_swap": record["material_swap"]} if isinstance(record.get("material_swap"), dict) else {}),
        # Where each filament's color came from, and a multi-color file
        # sliced into fewer colors with whether the person agreed
        # (kiln.slicer.carry_color_notes, kiln.printers.print_gate).
        **({"slot_colors": record["slot_colors"]} if isinstance(record.get("slot_colors"), dict) else {}),
        **({"colors_flattened": record["colors_flattened"]} if isinstance(record.get("colors_flattened"), dict) else {}),
        # The spool swaps a slice was made with and that the person asked for
        # them, or that a plan of swaps was offered for it (kiln.slicer).
        **({"color_swaps": record["color_swaps"]} if isinstance(record.get("color_swaps"), dict) else {}),
    }


_NOTHING: dict[str, Any] = {
    "part": PART_UNKNOWN, "lineage_id": None, "matched_by": None, "file_sha256": None, "model_sha256": None,
    "part_sha256": None,
    "signature": "", "signature_v2": "", "profile": None, "stated": {}, "soft_nozzle": None,
}


def resolve(
    file_name: str | None, *, local_paths: list[str] | tuple[str, ...] = (), keep_foreign: bool = True,
    plate_number: int | None = None, printed_sha256: str | None = None,
) -> dict[str, Any]:
    """What *file_name* (as the printer knows it) is a print of.

    *local_paths* are copies of that file on this disk, most trusted first:
    the first that is a print file is it, or, when *printed_sha256* names the
    bytes that print, the first that holds them.  Those bytes answer alone
    (:func:`_slice_of`), and ``matched_by`` is ``content``.  Neither a stamp
    in the file nor its name speaks for bytes no slice's record holds.

    With no bytes to ask about, the record pinned when this name last started
    answers (``start``), else the newest one of that name (``name``).

    The answer's ``part`` is one of :data:`PART_SLICED_HERE` (with the
    model's content hash and, when read, its shape signatures),
    :data:`PART_NO_MODEL` (a file Kiln did not slice, with what the file
    states) or :data:`PART_UNKNOWN`; ``file_sha256`` is the hash it was asked
    by.  *keep_foreign* ``False`` is for a reader that only looks: nothing is
    kept about the file.  *plate_number* names the plate a start prints, for
    a sliced 3MF of several plates.  Never raises.
    """
    if _hosted():
        return dict(_NOTHING)
    sha = printed_sha256 or None
    try:
        base = os.path.basename(str(file_name or ""))
        copy: str | None = None
        stamped = False
        for path in local_paths:
            stamps = _stamps_of_print_file(path, plate_number) if isinstance(path, str) and path else None
            own = _sha256(path) if stamps is not None else None
            if own and own == (sha or own):
                copy, sha, stamped = path, own, bool(stamps)
                break
        with _lock:
            data = _load()
        if sha is None:
            return _by_name(data, base)
        record = _slice_of(data, sha)
        if record is None and copy:
            record = _made_from_a_slice(copy, sha, base if keep_foreign else None)
        if record is None:
            kept = (r for r in reversed(data["records"]) if r.get("kind") and _names(r, "sha256", sha))
            record = next(kept, None)
        if record is not None:
            return _answer(record, "content", sha)
        if keep_foreign:
            return _keep_foreign(copy, base or os.path.basename(copy or ""), plate_number, sha256=sha, stamped=stamped)
    except Exception:  # noqa: BLE001 -- an unanswerable file is an unknown part
        logger.debug("print lineage not resolved", exc_info=True)
    return {**_NOTHING, "file_sha256": sha}


def _by_name(data: dict[str, Any], base: str) -> dict[str, Any]:
    """The answer for a file known by the name *base* alone."""
    records = data["records"][::-1] if base else []
    pinned = next((s.get("id") for s in reversed(data["starts"]) if s.get("name") == base), None)
    started = next((r for r in records if pinned and r.get("id") == pinned), None)
    if started is not None:
        return _answer(started, "start")
    named = next((r for r in records if _names(r, "name", base)), None)
    return _answer(named, "name") if named is not None else dict(_NOTHING)


def models_behind(lineage_id: str | None, file_name: str | None) -> list[tuple[str, ...]]:
    """The hashes of the model behind each file a print may be of: the one the
    record *lineage_id* is of, or, with no record named, every one known under
    *file_name*, since a name does not say which of them the printer holds.
    A file Kiln did not slice is its own model, and one no record knows has
    none.

    A slice whose record, or whose model, cannot be told is said to
    :func:`kiln.unread_records.note`."""
    from kiln.monitor_twin import sliced_entry_for

    base = os.path.basename(str(file_name or ""))
    with _lock:
        data = _load()
    if lineage_id:
        entry, ids, names = {}, {lineage_id}, set()
    else:
        # The Monitor's list joins the name a printer keeps an upload under
        # to the slice's own.
        entry = sliced_entry_for(base) or {}
        ids = {s.get("id") for s in data["starts"] if base and s.get("name") == base}
        names = {base, *(os.path.basename(str(entry.get(key) or "")) for key in ("output", "wrapped"))} - {""}
    behind = [r for r in data["records"] if r.get("id") in ids or any(_names(r, "name", name) for name in names)]
    if ids - {r.get("id") for r in behind} or (not behind and (entry or not base)):
        unread_records.note(f"the slice behind {base or 'a print with no name'}")
    models = []
    for record in behind:
        model = record.get("model") if isinstance(record.get("model"), dict) else {}
        hashes = tuple(h for h in (model.get("sha256"), model.get("part_sha256")) if h)
        if record.get("kind"):
            hashes = tuple(f["sha256"] for f in record.get("files") or [] if isinstance(f, dict) and f.get("sha256"))
        elif not hashes:
            unread_records.note(f"the model {base} was sliced from")
        models.append(hashes)
    return models


def _made_from_a_slice(path: str, sha256: str, joins_as: str | None) -> dict[str, Any] | None:
    """The slice behind a print file no record holds yet, or ``None``: less
    the previews Kiln puts under a file's first line it is a file that slice's
    record holds, or the tool call under way wrote it from the files it was
    handed, all of them that slice's.  It joins the record under the name
    *joins_as*, when there is one."""
    from kiln.made_from import handed_for
    from kiln.printers.gcode_complete import sha256_before_previews

    before, handed = sha256_before_previews(path), handed_for(path, sha256)
    if not before and not handed:
        return None
    with _lock:
        data = _load()
        record = _slice_of(data, before) or _slice_behind(data, handed)
        if record is not None and joins_as:
            _add_file(record, joins_as, sha256)
            _save(data)
    return record


def _keep_foreign(
    path: str | None, name: str, plate_number: int | None = None, *, sha256: str, stamped: bool = False,
) -> dict[str, Any]:
    """Keep and answer a print file no slice's record holds: no model, and
    what its copy at *path* states.  A file with a stamp, or with no copy on
    this disk, is not said to have no model.  The print's row names this
    record, so no slice of the same name answers for that print later."""
    record: dict[str, Any] = {
        "id": uuid.uuid4().hex[:16],
        "at": time.time(),
        "kind": PART_NO_MODEL if path and not stamped else PART_UNKNOWN,
        "stamped": False,
        "files": [{"name": name, "sha256": sha256, "kind": "foreign"}],
        "model": {"sha256": None, "signature": "", "signature_v2": ""},
        "profile": None,
        "stated": stated_facts(path, plate_number) if path else {},
    }
    with _lock:
        data = _load()
        data["records"].append(record)
        _save(data)
    return _answer(record, "content", sha256)


def soft_nozzle_of(lineage_id: str | None) -> dict[str, Any] | None:
    """What the owner said to print anyway in the slice record *lineage_id*
    names (:func:`note_soft_nozzle`), or ``None``.  Never raises."""
    if not isinstance(lineage_id, str) or not _ID.match(lineage_id) or _hosted():
        return None
    try:
        with _lock:
            data = _load()
        record = next((r for r in reversed(data["records"]) if r.get("id") == lineage_id), None)
    except Exception:  # noqa: BLE001 -- an unread record says nothing
        logger.debug("slice record %s not read", lineage_id, exc_info=True)
        return None
    kept = (record or {}).get("soft_nozzle")
    return kept if isinstance(kept, dict) else None


def note_print_started(file_name: str | None, lineage_id: str | None) -> None:
    """Pin the record a print of *file_name* just started with, so its
    ending is answered by this record whatever is sliced to that name
    later.  With no *lineage_id* the last print's pin is taken off: it says
    nothing about this one.  Never raises."""
    if not file_name or _hosted():
        return
    known = isinstance(lineage_id, str) and bool(_ID.match(lineage_id))
    try:
        base = os.path.basename(str(file_name))
        with _lock:
            data = _load()
            others = [s for s in data["starts"] if s.get("name") != base]
            if not known and len(others) == len(data["starts"]):
                return
            data["starts"] = others + ([{"name": base, "id": lineage_id, "at": time.time()}] if known else [])
            _save(data)
    except Exception:  # noqa: BLE001
        logger.debug("print-start lineage pin not written", exc_info=True)


def local_copies(file_name: str | None, kwargs: dict[str, Any] | None = None) -> list[str]:
    """The copies of a printer-side *file_name* on this disk: the one the
    door named, the name itself when it is a path, the file Kiln sliced or
    wrapped under that name, the copy this session uploaded.  Never raises."""
    out: list[str] = []
    try:
        named = next(
            (
                kwargs[k]
                for k in ("local_file_path", "source_path", "local_path", "gcode_path", "file_path", "threemf_path")
                if isinstance((kwargs or {}).get(k), str) and (kwargs or {})[k]
            ),
            None,
        )
        from kiln.plate_state import _local_candidates

        out.extend(_local_candidates(file_name, named))
    except Exception:  # noqa: BLE001
        logger.debug("local copies not listed", exc_info=True)
    try:
        from kiln.spool_usage import _uploaded_copy

        uploaded = _uploaded_copy(file_name)
        if uploaded and os.path.isfile(uploaded) and uploaded not in out:
            out.append(uploaded)
    except Exception:  # noqa: BLE001
        pass
    return out


def signatures_for(file_name: str | None) -> tuple[str, str]:
    """The ``(v1, v2)`` shape signatures of the model a print of *file_name*
    was sliced from on this computer, or ``("", "")``.  Never raises."""
    flush(timeout=30.0)
    answer = resolve(file_name)
    if answer["part"] != PART_SLICED_HERE:
        return ("", "")
    return (answer["signature"], answer["signature_v2"])


__all__ = [
    "PART_NO_MODEL",
    "PART_SLICED_HERE",
    "PART_UNKNOWN",
    "SHARE_SLICE_SIGNATURES",
    "STAMP_KEY",
    "changed_here",
    "flush",
    "local_copies",
    "note_print_started",
    "note_soft_nozzle",
    "note_wrapped",
    "read_stamps",
    "soft_nozzle_of",
    "record_slice",
    "resolve",
    "signatures_for",
    "stated_facts",
]
