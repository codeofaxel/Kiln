"""Which print is this?"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from typing import Any

from kiln.printers.progress_motion import normalize_job_label

logger = logging.getLogger(__name__)

# Values a backend reports in an id-shaped field that are not identities
_SENTINEL_IDS = frozenset({"", "0", "-1", "none", "null", "nil", "n/a"})

_START_TOLERANCE_S = 900.0

#: The three answers :func:`compare` gives.
SAME = "same"
DIFFERENT = "different"
UNKNOWN = "unknown"


@dataclass(frozen=True)
class JobIdentity:
    """A resolved answer to "which print is this?"."""

    native: str | None = None
    label: str | None = None
    started_at: float | None = None  # wall-clock epoch seconds, estimated

    @property
    def is_usable(self) -> bool:
        """True when this identity can be compared to another one."""
        return bool(self.native) or bool(self.label)

    def to_dict(self) -> dict[str, Any]:
        """Serialisable form, for a store that must outlive the process."""
        return {"native": self.native, "label": self.label, "started_at": self.started_at}

    @classmethod
    def from_dict(cls, data: Any) -> JobIdentity | None:
        """Rebuild from :meth:`to_dict` output, or ``None`` if unreadable."""
        if not isinstance(data, dict):
            return None
        native = data.get("native")
        label = data.get("label")
        started_at = data.get("started_at")
        try:
            started = float(started_at) if started_at is not None else None
        except (TypeError, ValueError):
            started = None
        ident = cls(
            native=str(native) if isinstance(native, (str, int)) and str(native) else None,
            label=str(label) if isinstance(label, str) and label else None,
            started_at=started,
        )
        return ident if ident.is_usable else None


def clean_native_id(value: Any) -> str | None:
    """A vendor id, or ``None`` when the field is really a placeholder."""
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text or text.lower() in _SENTINEL_IDS:
        return None
    return text


def resolve(job: Any, *, native_id: Any = None, now: float | None = None) -> JobIdentity | None:
    """Identity for the print described by *job*, or ``None`` if unresolvable."""
    try:
        native = clean_native_id(native_id)
        if native is None:
            native = clean_native_id(getattr(job, "job_id", None))
        if native is not None:
            return JobIdentity(native=native)
        # No id: the derived rung
        return resolve_label(job, now=now)
    except Exception:  # noqa: BLE001 — asking a question must never raise
        logger.debug("job identity could not be resolved", exc_info=True)
        return None


def resolve_label(job: Any, *, now: float | None = None) -> JobIdentity | None:
    """The derived rung on its own: label plus start estimate, ignoring any id."""
    try:
        label = normalize_job_label(getattr(job, "file_name", None))
        if not label:
            return None

        elapsed = getattr(job, "print_time_seconds", None)
        started_at: float | None = None
        if elapsed is not None:
            try:
                started_at = (time.time() if now is None else now) - float(elapsed)
            except (TypeError, ValueError):
                started_at = None
        return JobIdentity(label=label, started_at=started_at)
    except Exception:  # noqa: BLE001 — asking a question must never raise
        logger.debug("job label could not be resolved", exc_info=True)
        return None


def compare(a: JobIdentity | None, b: JobIdentity | None) -> str:
    """Whether *a* and *b* are the same print: ``SAME``, ``DIFFERENT`` or ``UNKNOWN``."""
    try:
        if a is None or b is None or not a.is_usable or not b.is_usable:
            return UNKNOWN

        if a.native is not None or b.native is not None:
            if a.native is None or b.native is None:
                return UNKNOWN
            return SAME if a.native == b.native else DIFFERENT

        if a.label != b.label:
            return DIFFERENT
        if a.started_at is None or b.started_at is None:
            return SAME
        gap = abs(a.started_at - b.started_at)
        if gap <= _START_TOLERANCE_S:
            return SAME
        # A NaN or infinite estimate fails both tests; it is not evidence.
        return DIFFERENT if math.isfinite(gap) else UNKNOWN
    except Exception:  # noqa: BLE001
        logger.debug("job identity comparison failed", exc_info=True)
        return UNKNOWN


def same_job(a: JobIdentity | None, b: JobIdentity | None) -> bool:
    """Whether *a* and *b* are the same print."""
    return compare(a, b) == SAME


#: Unseen this long, the printer has had time to end one print and begin another.
OUT_OF_SIGHT_S = 60.0
#: How far back a print's progress has to be, in percent, to be a new run of the same file.
_STARTED_OVER_PERCENT = 5.0


def _named(job: Any) -> JobIdentity | None:
    """The name *job* goes by.  The place a printer reads a plate from is none."""
    from kiln.printers.base import is_plate_path

    return None if is_plate_path(getattr(job, "file_name", None)) else resolve_label(job)


def _figure(job: Any, name: str) -> float | None:
    """A number *job* reports, or ``None``."""
    value = getattr(job, name, None)
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    return float(value) if ok else None


class SeenAs:
    """One print as a watch has seen it: every id and name it went by, how far
    it had got and when, to tell another print from it.  Kept by whatever
    watches a print, and fed at every reading it takes the print's word from.
    *under_way*: the print is past its start, where a printer can still be
    naming the one before."""

    def __init__(self, *, under_way: bool = False) -> None:
        self.ids: set[str] = set()
        self.names: dict[str, JobIdentity] = {}
        self._seen_at = 0.0
        self._percent: float | None = None
        self._printed_for: float | None = None
        self._got_further = under_way

    def __bool__(self) -> bool:
        return bool(self.ids or self.names)

    def remember(self, job: Any) -> None:
        """Take in a reading of the print watched, which *job* is."""
        job_id, named = clean_native_id(getattr(job, "job_id", None)), _named(job)
        if job_id is not None:
            self.ids.add(job_id)
        # Never a known start traded for none.
        if named is not None and (named.label not in self.names or named.started_at is not None):
            self.names[named.label] = named
        percent, printed_for = _figure(job, "completion"), _figure(job, "print_time_seconds")
        if percent is not None:
            self._got_further = self._got_further or (self._percent is not None and percent > self._percent)
            self._percent = percent
        if printed_for is not None:
            self._printed_for = printed_for
        self._seen_at = time.time()

    def compare(self, job: Any) -> str:
        """Whether *job* is the print watched: ``SAME``, ``DIFFERENT`` or
        ``UNKNOWN``.  Judged by ids when both sides have one, else by names;
        the same name with a later start is told apart by the print's own
        clock where that can tell them."""
        job_id, named = clean_native_id(getattr(job, "job_id", None)), _named(job)
        if job_id is not None and self.ids:
            return SAME if job_id in self.ids else DIFFERENT
        if named is None or not self.names:
            return UNKNOWN
        if named.label not in self.names:
            return DIFFERENT
        answer = compare(named, self.names[named.label])
        if answer != DIFFERENT:
            return answer
        if named.started_at is not None and named.started_at < self._seen_at:
            return SAME                 # it was printing already when it was last seen
        printed_for = _figure(job, "print_time_seconds")
        went_back = printed_for is not None and self._printed_for is not None and printed_for < self._printed_for
        return DIFFERENT if went_back else UNKNOWN

    def may_be_a_new_run(self, job: Any) -> bool:
        """Whether *job* is the same file, either paused for long since it was
        last seen or begun again, with nothing to say which."""
        named = _named(job)
        return named is not None and named.label in self.names and self.compare(job) == UNKNOWN

    def moved_on(self, job: Any, *, unseen_for: float | None = None) -> bool:
        """Take in what is on the printer *unseen_for* seconds after the last
        reading: ``True`` when it is another print than the one watched.  Out
        of sight, another id or name is another print, and so is the same file
        well behind.  In sight, one print can go by two names, so it has to be
        behind a print seen getting further, or go by neither its id nor its
        name."""
        unseen_for = time.time() - self._seen_at if unseen_for is None else unseen_for
        answer, percent = self.compare(job), _figure(job, "completion")
        behind = 0.0 if percent is None or self._percent is None else self._percent - percent
        if unseen_for >= OUT_OF_SIGHT_S:
            new_run = behind > _STARTED_OVER_PERCENT and clean_native_id(getattr(job, "job_id", None)) not in self.ids
            another = answer == DIFFERENT or new_run
        elif answer == DIFFERENT and self._got_further and self._goes_by_nothing_known(job):
            another = True
        elif answer == DIFFERENT and percent is None:
            return False                # no telling yet, so its name is not taken for the print's
        else:
            another = answer == DIFFERENT and behind > 0 and self._got_further
        if not another:
            self.remember(job)
        return another

    def _goes_by_nothing_known(self, job: Any) -> bool:
        """Whether *job* states an id and a name, and the print watched, which
        has both, was never seen by either."""
        job_id, named = clean_native_id(getattr(job, "job_id", None)), _named(job)
        return bool(
            job_id and named is not None and self.ids and self.names
            and job_id not in self.ids and named.label not in self.names
        )

    def another_print(self, state: Any, job: Any, *, unseen_for: float) -> bool:
        """Whether a reading taken *unseen_for* seconds after the last one is
        about another print: the one on the printer now, or, on a printer that
        is done, one it ended in a stretch long enough for another."""
        from kiln.printers.base import PRINT_OVER_STATES

        if getattr(state, "is_occupied", False) is True:
            return self.moved_on(job, unseen_for=unseen_for)
        done = state.confirmed_state in PRINT_OVER_STATES
        return done and unseen_for >= OUT_OF_SIGHT_S and self.compare(job) == DIFFERENT
