"""Open a ZIP that came from outside the process without letting it exhaust memory.

A 3MF, a sliced-print file, a marketplace download, a file pulled off a
printer — each is a ZIP a stranger produced, and nothing in the format bounds
how large it unpacks.  Where one process serves many people, an in-process
blow-up is an outage, not one slow request.

**The read ceiling.**  Every whole-member ``read()`` through
:meth:`open` (``zf.read(name)``, ``zf.open(name).read()``,
``ET.parse(zf.open(name))``) decompresses in steps no larger than the
per-member read ceiling, whatever size the member's header declares; an
honest member reads byte-identical.

**The shape pre-check** at open refuses, before a byte is decompressed: too
many members, a member named more than once (a reader that goes by name would
read the last of them once for each), a compression method other than stored
or deflated, and an absurd declared total.  The caps are generous, so a real file of any size
the upload doors accept is never refused.

**Honest bounds.**  The read ceiling bounds a whole ``read()``; a reader that
asks for an explicit length (``read(n)``) or streams in blocks (``ET.parse``,
``read_member_text``) is governed by that length, which is already bounded.
The member-count cap is checked after ``zipfile`` has parsed the central
directory, so it bounds a reader's per-member work, not the directory parse
itself — that cost is bounded instead by the archive's own byte size, which
the upload doors cap.
"""

from __future__ import annotations

import contextlib
import logging
import os
import tempfile
import zipfile
from collections.abc import Iterator
from typing import Any

logger = logging.getLogger(__name__)

_MiB = 1024 * 1024

#: A whole-member ``read()`` decompresses in steps of this many bytes, so a
#: lying-header member cannot balloon a whole read past it, and an honest
#: large read costs nothing extra.
_MEMBER_READ_CEILING = 8 * _MiB

#: Generous shape caps, a backstop against the absurd; the per-member read
#: ceiling is the primary memory defense.  1 GiB declared total and 100k
#: members.
#
# There is no compression-ratio cap: the read ceiling bounds each whole read
# and the total cap bounds the sum.
_MAX_MEMBERS = 100_000
_MAX_UNCOMPRESSED_BYTES = 1024 * _MiB
_SAFE_COMPRESSIONS = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})


class UntrustedArchiveError(zipfile.BadZipFile, ValueError):
    """An untrusted ZIP refused before it could exhaust memory.

    Subclasses BOTH :class:`zipfile.BadZipFile` and :class:`ValueError`, so
    every handler that already catches a corrupt ZIP catches this one in the
    same place.
    """


class UntrustedZipFile(zipfile.ZipFile):
    """A read-only :class:`zipfile.ZipFile` that bounds what an untrusted
    archive can cost: a shape pre-check at open, and a per-member read ceiling
    that caps every whole-member ``read()``.

    Drop-in for ``zipfile.ZipFile(path)`` / ``zipfile.ZipFile(path, "r")`` at
    any site that opens an archive from outside the process.  Write modes are
    rejected — a ZIP Kiln is WRITING is not untrusted input.
    """

    def __init__(
        self,
        file: Any,
        mode: str = "r",
        *args: Any,
        max_members: int = _MAX_MEMBERS,
        max_uncompressed_bytes: int = _MAX_UNCOMPRESSED_BYTES,
        read_ceiling: int = _MEMBER_READ_CEILING,
        **kwargs: Any,
    ) -> None:
        if mode != "r":
            raise ValueError(
                f"UntrustedZipFile is read-only; got mode {mode!r}. A ZIP Kiln "
                "writes is not untrusted input — open it with zipfile.ZipFile."
            )
        self._read_ceiling = read_ceiling
        super().__init__(file, "r", *args, **kwargs)
        try:
            self._check_shape(max_members, max_uncompressed_bytes)
        except BaseException:
            self.close()
            raise

    def _check_shape(self, max_members: int, max_bytes: int) -> None:
        infos = self.infolist()
        if len(infos) > max_members:
            raise UntrustedArchiveError(
                f"archive names {len(infos)} members (limit {max_members})"
            )
        if len({info.filename for info in infos}) < len(infos):
            raise UntrustedArchiveError(
                "this file holds two entries with the same name, which no program that makes these files writes. "
                "Save it again from the program that made it"
            )
        total = 0
        for info in infos:
            if info.compress_type not in _SAFE_COMPRESSIONS:
                raise UntrustedArchiveError(
                    f"member {info.filename!r} uses an unsupported compression "
                    f"method ({info.compress_type}); only stored and deflate are read"
                )
            total += info.file_size
            if total > max_bytes:
                raise UntrustedArchiveError(
                    f"archive unpacks to over {max_bytes} bytes"
                )

    def open(  # noqa: A003 — matches zipfile.ZipFile.open
        self,
        name: Any,
        mode: str = "r",
        pwd: Any = None,
        *,
        force_zip64: bool = False,
    ) -> Any:
        fh = super().open(name, mode, pwd, force_zip64=force_zip64)
        if mode == "r":
            # ZipExtFile.read() with no length decompresses in MAX_N steps;
            # shadow it per-instance so a lying header cannot balloon a whole
            # read.  Suppress AttributeError for any future handle that is not
            # a ZipExtFile — the guard is best-effort, never a new failure.
            with contextlib.suppress(AttributeError):
                fh.MAX_N = self._read_ceiling
        return fh


@contextlib.contextmanager
def open_untrusted_zip(file: Any, **kwargs: Any) -> Iterator[UntrustedZipFile]:
    """Open an untrusted archive as a context manager.

    The common entry point where ``with open_untrusted_zip(path) as zf:`` reads
    cleaner than constructing the class directly.  Raises
    :class:`UntrustedArchiveError` for an archive that fails the shape check
    and ``zipfile.BadZipFile`` for a non-ZIP — the exceptions readers already
    handle.
    """
    zf = UntrustedZipFile(file, **kwargs)
    try:
        yield zf
    finally:
        zf.close()


def replace_member(path: str, member: str, data: str | bytes) -> bool:
    """Write *data* as *member* of the ZIP at *path*, replacing any copy it
    held; every other member is kept, read through :func:`open_untrusted_zip`.
    Returns whether the file now holds it; on ``False`` *path* is unchanged."""
    folder = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".kiln_zip_", suffix=os.path.splitext(path)[1], dir=folder)
    os.close(fd)
    try:
        with open_untrusted_zip(path) as src, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as dst:
            for item in src.infolist():
                if item.filename != member:
                    dst.writestr(item, src.read(item.filename))
            dst.writestr(member, data)
        os.replace(tmp, path)
        return True
    except Exception:  # noqa: BLE001 -- a file that cannot take the member keeps what it had
        logger.debug("%s not written into %s", member, path, exc_info=True)
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        return False
