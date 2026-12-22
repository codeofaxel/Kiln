"""Names the saved version of a finished print whose row does not name one.

A print is tied to its design when it starts
(:func:`kiln.auto_record_hook.print_identity_at_start`).  Two kinds of print
cannot be: a part printed first and saved once it came out well, and a print
started at the printer's own screen, which no Kiln door saw begin.  Their rows
are looked at again whenever a print ends and whenever a version is saved
(:func:`link_soon`), and filled in when this computer's records can now say
which design it was.

Only blanks are filled, and only from records:

* a print whose file Kiln saw and no slice's record held stays without one:
  its name says nothing against its bytes;
* a print Kiln sliced is known by the hash its model had then, or by the hash
  Kiln writes into the name of a model from a design's own folder;
* a print Kiln did not see start is known by its name and its height
  together: the job carries the name of a file Kiln sliced here before the
  print ended, and it finished on the layer that file finishes on.  A name by
  itself is never enough, and neither is a print that stopped short.
"""

from __future__ import annotations

import logging
import re
import threading
from typing import Any

logger = logging.getLogger(__name__)

#: The newest prints looked at in one pass.
MAX_ROWS = 300
#: How far a printer's last layer may be from the sliced file's: printers
#: differ on whether the first layer is 0 or 1, and on the first one's height.
_LAYERS_APART = 2
#: Every plate a slicer writes is called this, so it names no file.
_PLATE_NAME = re.compile(r"^plate_\d+$")
#: A model Kiln filed in a design's folder, with or without what Kiln adds to
#: the name of a copy it centers for the slicer.
_FILED_MODEL = re.compile(r"^mesh[.-]([0-9a-f]{16})(?:\.v\d+)?(?:_bedcentered|_placed)?$")

_pass = threading.Lock()


def link_soon() -> None:
    """Run :func:`link` on a thread of its own: neither a save nor a status
    read waits for it.  Never raises."""
    try:
        from kiln.runtime_env import is_hosted_multitenant

        if is_hosted_multitenant():
            return
        threading.Thread(target=_link_quietly, name="kiln-print-links", daemon=False).start()
    except Exception:  # noqa: BLE001 -- a record never costs a save or a read
        logger.debug("print links not looked at", exc_info=True)


def _link_quietly() -> None:
    try:
        # A pass already looking will not see a row written since it began,
        # so this one waits its turn rather than being dropped.
        with _pass:
            link()
    except Exception:  # noqa: BLE001
        logger.debug("print links not looked at", exc_info=True)


def link(*, db: Any = None) -> int:
    """Name the design of every recent print that has none and now can be
    named; how many were."""
    from kiln import held_versions, print_lineage

    if db is None:
        from kiln.persistence import get_db

        db = get_db()
    rows = db.prints_without_a_design(limit=MAX_ROWS)
    if not rows:
        return 0
    with print_lineage._lock:
        records = print_lineage._load()["records"]
    linked = 0
    with held_versions.one_reading():
        for row in rows:
            if row.get("part_source") in (print_lineage.PART_NO_MODEL, print_lineage.PART_UNKNOWN):
                continue
            record = _record_of(row, records)
            shas = _model_hashes(record) or held_versions.filed_as(_hash_in_name(row))
            found = held_versions.traced(shas) if shas else {}
            if found and record is not None and not row.get("lineage_id"):
                found = _sure_of(found, record, records, held_versions)
            if found and db.name_the_design_printed(
                row["id"], design_id=found["design_id"], version_id=found.get("version_id"),
                lineage_id=(record or {}).get("id"),
            ):
                linked += 1
    if linked:
        from kiln.outcome_courier import push_soon

        push_soon()
    return linked


def _sure_of(found: dict[str, str], record: dict[str, Any], records: list[dict[str, Any]], held: Any) -> dict[str, str]:
    """*found*, for a print matched by its file's name: the version only when
    every slice written under that name was of the one model.  Slices of two
    models under one name leave the design, when they share it, and no
    version; of two designs, nothing.  The printer may hold either file."""
    from kiln.persistence import _file_stem_token

    def names(r: dict[str, Any]) -> set[str]:
        return {_file_stem_token(f.get("name")) for f in r.get("files") or [] if isinstance(f, dict)}

    own = names(record)
    models = {tuple(_model_hashes(r)) for r in records if names(r) & own}
    if len(models) <= 1:
        return found
    designs = {(held.traced(list(m)) or {}).get("design_id") for m in models if m}
    return {"design_id": found["design_id"]} if designs == {found["design_id"]} else {}


def _model_hashes(record: dict[str, Any] | None) -> list[str]:
    model = (record or {}).get("model")
    model = model if isinstance(model, dict) else {}
    return [model[k] for k in ("sha256", "part_sha256") if isinstance(model.get(k), str) and model[k]]


def _record_of(row: dict[str, Any], records: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The slice *row* is a print of: the one it names, else the newest one
    whose file it carries the name of and finished as tall as (:func:`_sure_of`
    says how far that match is trusted)."""
    if row.get("lineage_id"):
        return next((r for r in reversed(records) if r.get("id") == row["lineage_id"]), None)
    names = _names(row)
    ended = row.get("ended_at") or row.get("created_at") or 0.0
    layer = row.get("layer_at_end")
    if not names or row.get("outcome") != "success" or not isinstance(layer, int):
        return None
    from kiln.persistence import _file_stem_token

    for record in reversed(records):
        files = {_file_stem_token(f.get("name")) for f in record.get("files") or [] if isinstance(f, dict)}
        if files & names and float(record.get("at") or 0.0) <= ended:
            # The printer holds the last file sent under a name, so only the
            # newest slice of that name is asked.
            layers = _layers(record)
            return record if layers is not None and abs(layers - layer) <= _LAYERS_APART else None
    return None


def _names(row: dict[str, Any]) -> set[str]:
    from kiln.persistence import _file_stem_token

    stems = {_file_stem_token(row.get("job_id")), _file_stem_token(row.get("file_name"))}
    return {s for s in stems if s and not _PLATE_NAME.match(s)}


def _layers(record: dict[str, Any]) -> float | None:
    stated = record.get("stated") if isinstance(record.get("stated"), dict) else {}
    size = stated.get("size_mm") if isinstance(stated.get("size_mm"), dict) else {}
    tall, each = size.get("z"), stated.get("layer_height_mm")
    if not isinstance(tall, (int, float)) or not isinstance(each, (int, float)) or each <= 0:
        return None
    return tall / each


def _hash_in_name(row: dict[str, Any]) -> str | None:
    import os

    for name in (row.get("file_name"), row.get("job_id")):
        base = os.path.basename(str(name or "")).lower()
        for tail in (".gcode.3mf", ".gcode", ".3mf"):
            base = base.removesuffix(tail)
        filed = _FILED_MODEL.match(base)
        if filed is not None:
            return filed.group(1)
    return None
