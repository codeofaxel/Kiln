"""Printer registry — manages multiple printer backends by name.

The registry is the single source of truth for all configured printers.
Agents interact with printers by name (e.g. ``"voron-350"``, ``"ender-farm-1"``)
rather than managing connection details directly.

Example::

    registry = PrinterRegistry()
    registry.register("voron", OctoPrintAdapter("http://voron.local", "KEY"))
    registry.register("ender", MoonrakerAdapter("http://ender.local"))

    state = registry.get("voron").get_state()
    all_idle = registry.get_idle_printers()
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Any, TypeVar

from kiln.print_signoff import require_signoff
from kiln.printers.base import (
    PrinterAdapter,
    PrinterStatus,
    name_printer_for_outcomes,
)

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

# Per-printer timeout for fleet queries (seconds).
_FLEET_QUERY_TIMEOUT: float = 10.0
# Extra time a fleet query allows printers queued behind the first twenty.
_FLEET_QUERY_SLACK: float = 5.0


@dataclass
class PrinterMetadata:
    """Metadata for a registered printer.

    :param site: Physical site/location name (e.g. ``"Building A"``).
    :param tags: Arbitrary key-value tags for filtering.
    :param registered_at: Unix timestamp of registration.
    """

    site: str = ""
    tags: dict[str, str] = field(default_factory=dict)
    registered_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "site": self.site,
            "tags": dict(self.tags),
            "registered_at": self.registered_at,
        }


def _normalize_host(host: str) -> str:
    """Reduce a printer address to a comparable form.

    ``http://192.168.1.6:7125/`` and ``192.168.1.6:7125`` address the same
    machine.  The port is KEPT — two print servers on one box (two
    Moonraker instances behind one Pi) are genuinely two printers.
    """
    text = str(host or "").strip().lower()
    for scheme in ("https://", "http://"):
        if text.startswith(scheme):
            text = text[len(scheme):]
            break
    return text.rstrip("/")


#: The registry's name for whichever printer is active.  A saved printer that
#: is the active one is registered under its own name AND under this one.
ACTIVE_ALIAS = "default"


def machine_fingerprint(adapter: PrinterAdapter) -> str:
    """Return a stable identity for the physical machine behind *adapter*.

    Names are labels, not identity: the active printer is registered as
    ``"default"`` and under its config.yaml name, and both names give the
    same fingerprint.

    Serial wins when the backend reports one as text; nothing but text
    counts as a serial.  Otherwise the normalized address identifies the
    box (a USB printer's address is its port).  An adapter that exposes
    neither falls back to its own object identity and is never merged with
    another machine.
    """
    family = str(getattr(adapter, "name", "") or type(adapter).__name__).lower()
    serial = next(
        (
            value.strip()
            for value in (getattr(adapter, "serial", None), getattr(adapter, "_serial", None))
            if isinstance(value, str) and value.strip()
        ),
        "",
    )
    if serial:
        return f"{family}:serial:{serial.lower()}"
    host = _normalize_host(
        getattr(adapter, "host", None) or getattr(adapter, "_host", None) or ""
    )
    if host:
        return f"{family}:host:{host}"
    return f"{family}:object:{id(adapter):x}"


def saved_machine_key(printer_type: str, address: str) -> str:
    """The machine a printer's settings point at: its type and its address
    (a USB printer's port), the address compared as :func:`machine_fingerprint`
    compares it.  Empty when there is no address.

    The doors that put a saved printer in the registry ask this before they
    open one, so a machine already open in this process is used again rather
    than opened a second time.
    """
    kind = str(printer_type or "").strip().lower()
    try:
        from kiln.cli.config import _normalize_printer_type

        kind = _normalize_printer_type(kind)
    except Exception:  # noqa: BLE001 -- the type as given
        pass
    where = _normalize_host(address)
    return f"{kind}:{where}" if kind and where else ""


@dataclass(frozen=True)
class SavedMachine:
    """A saved printer as its settings describe it, with nothing opened.

    It answers what a record about the machine is looked up by, and holds no
    way to reach the printer: who it is (:func:`machine_fingerprint` gives it
    the identity of the adapter those settings open) and which model it was
    set up as.
    """

    #: What the adapter for its kind of printer calls itself.
    name: str
    host: str
    serial: str = ""
    printer_model: str = ""

    def declared_printer_model(self) -> str | None:
        return self.printer_model or None


#: Attribute a door puts on an adapter it opened from settings: the
#: :func:`saved_machine_key` of those settings.
MACHINE_KEY_ATTR = "_kiln_machine_key"


def mark_machine_key(adapter: Any, key: str) -> None:
    """Record on *adapter* the machine its settings point at.  Never raises."""
    if not key:
        return
    try:
        setattr(adapter, MACHINE_KEY_ATTR, key)
    except Exception:  # noqa: BLE001 -- an adapter that takes no attributes is found by name only
        logger.debug("machine key not recorded on %r", adapter, exc_info=True)


def stable_machine_fingerprint(adapter: PrinterAdapter) -> str | None:
    """:func:`machine_fingerprint` when it names the MACHINE, else ``None``.

    An adapter with neither serial nor address fingerprints as its own object
    id -- distinct per process, meaningless across them.  A print row keyed on
    that would split one machine's history per restart, and a routing read
    keyed on it would never find the rows.  One rule, read by the print row's
    start (:func:`kiln.auto_record_hook.print_identity_at_start`) and by the
    routing candidate builder, so what is written is what is read back.
    """
    try:
        fp = machine_fingerprint(adapter)
    except Exception:  # noqa: BLE001 -- identity never blocks a print or a route
        return None
    if not fp or ":object:" in fp:
        return None
    return fp


def same_machine(a: PrinterAdapter, b: PrinterAdapter) -> bool:
    """Whether two adapters drive one identified machine (never on a guess)."""
    first = stable_machine_fingerprint(a)
    return first is not None and first == stable_machine_fingerprint(b)


def _disconnect_adapter(adapter: PrinterAdapter, name: str = "") -> None:
    """Safely disconnect an adapter if it supports it.

    Not all backends have persistent connections (e.g. OctoPrint and
    Moonraker use stateless HTTP), so ``disconnect()`` is optional.
    """
    disconnect_fn = getattr(adapter, "disconnect", None)
    if disconnect_fn is None:
        return
    try:
        logger.info("Disconnecting old adapter for %r", name)
        disconnect_fn()
    except Exception as exc:
        logger.warning("Failed to disconnect adapter for %r: %s", name, exc)


class PrinterNotFoundError(KeyError):
    """Raised when a printer name is not in the registry.

    ``candidates`` names the registered printers a mention could have meant
    when there were several ("my bambu" with two Bambu Lab printers), so a
    door can ask which, rather than pick one.  Empty when nothing matched.
    """

    def __init__(self, name: str, candidates: list[str] | None = None, registered: list[str] | None = None) -> None:
        self.printer_name = name
        self.candidates = list(candidates or [])
        if self.candidates:
            message = (
                f"{name!r} could mean any of {', '.join(self.candidates)}: say which."
            )
        elif registered:
            message = f"Printer not found: {name!r}. Registered: {', '.join(registered)}."
        else:
            message = f"Printer not found: {name!r}"
        super().__init__(message)
        self.message = message

    def __str__(self) -> str:
        return self.message


#: Words a mention may lead with and mean nothing by.
_MENTION_LEAD_WORDS = ("my", "the", "our")


def _mention_key(value: str) -> str:
    """A name as a mention compares it: lower case, separators collapsed."""
    import re

    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def _mention_words(value: str) -> list[str]:
    words = _mention_key(value).split()
    while len(words) > 1 and words[0] in _MENTION_LEAD_WORDS:
        words = words[1:]
    return words


def _printer_vocabulary(name: str, adapter: Any) -> set[str]:
    """Every word that names this registered printer: its registered name,
    its declared model, the catalog names and aliases of that model, and
    its maker.  Read, never guessed: a printer with no declared model is
    known by its name alone."""
    words: set[str] = {_mention_key(name)}
    declared = ""
    try:
        declared = str(adapter.declared_printer_model() or "")
    except Exception:  # noqa: BLE001 -- a fake or a bare adapter: known by name alone
        declared = str(getattr(adapter, "_printer_model", "") or getattr(adapter, "_safety_profile_id", "") or "")
    if not declared:
        return words
    words.add(_mention_key(declared))
    try:
        from kiln.catalog_keys import resolve_printer_key
        from kiln.design_intelligence import _derive_manufacturer
        from kiln.motion_facts import catalog_keys
        from kiln.printers.bed_fit import _load_printer_intelligence

        key = resolve_printer_key(declared, catalog_keys())
        row = (_load_printer_intelligence() or {}).get(key) if key else None
        if key and isinstance(row, dict):
            from kiln.catalog_keys import listed_names

            words.add(_mention_key(key))
            for spelled in listed_names(str(row.get("display_name") or "")):
                words.add(_mention_key(spelled))
            for alias in row.get("aliases") or []:
                words.add(_mention_key(str(alias)))
            words.add(_mention_key(_derive_manufacturer(key, str(row.get("display_name") or ""))))
            words.add(_mention_key(_derive_manufacturer(key, "").split()[0]))
        else:
            # A printer outside the catalog, recorded as <make>_<model>:
            # its maker is the first word of that label.
            words.add(_mention_key(declared).split()[0])
    except Exception:  # noqa: BLE001 -- no catalog to read: the declared model still names it
        pass
    return {w for w in words if w}


def _resolve_mention(name: str, printers: dict[str, Any]) -> list[str] | None:
    """The registered names a mention of *name* could mean, or ``None``.

    Called under the registry lock.  One name is an answer; several are a
    question for the caller to put to the person; none is a miss.
    """
    words = _mention_words(name)
    if not words:
        return None
    asked = " ".join(words)
    # The registered name itself, with spacing, case and a lead word ignored.
    exact = [n for n in printers if _mention_key(n) == asked or " ".join(_mention_words(n)) == asked]
    if exact:
        return sorted(exact)
    # The printers whose vocabulary carries every word of the mention, as a
    # whole word or a whole name ("a1" matches "bambu lab a1"; "a" does not).
    hits: list[str] = []
    for registered, adapter in printers.items():
        vocabulary = _printer_vocabulary(registered, adapter)
        bag = {w for entry in vocabulary for w in entry.split()} | vocabulary
        if all(word in bag for word in words):
            hits.append(registered)
    return sorted(hits) or None


def resolve_saved_printer_mention(name: str, saved: dict[str, dict[str, Any]]) -> str | None:
    """The one saved printer (config.yaml entries, ``{name: entry}``) *name*
    mentions, or ``None``.  The same rule :meth:`PrinterRegistry.get` applies
    to live adapters, read off the saved entry's ``printer_model``."""

    class _Saved:
        def __init__(self, entry: dict[str, Any]) -> None:
            self._printer_model = str(entry.get("printer_model") or "")

        def declared_printer_model(self) -> str:
            return self._printer_model

    resolved = _resolve_mention(name, {n: _Saved(e) for n, e in saved.items() if isinstance(e, dict)})
    return resolved[0] if resolved and len(resolved) == 1 else None


class PrinterRegistry:
    """Thread-safe registry of named printer adapters.

    All access is serialized via a lock so the registry can be safely
    queried from MCP tool handlers running on different threads.
    """

    def __init__(self) -> None:
        self._printers: dict[str, PrinterAdapter] = {}
        self._metadata: dict[str, PrinterMetadata] = {}
        self._lock = threading.Lock()
        self._printer_locks: dict[str, threading.Lock] = {}

    # ------------------------------------------------------------------
    # Registration
    # ------------------------------------------------------------------

    def register(
        self,
        name: str,
        adapter: PrinterAdapter,
        *,
        site: str = "",
        tags: dict[str, str] | None = None,
    ) -> None:
        """Add or replace a printer in the registry.

        One machine is one live adapter, however many names it has:

        * replacing a name's adapter with another for the same machine
          replaces it under every name that held it;
        * an adapter is disconnected only once no name holds it;
        * the adapter answers to the name a person chose: registering it
          under :data:`ACTIVE_ALIAS` never renames an adapter that one of
          their names already holds.

        :param name: Unique human-readable name for this printer.
        :param adapter: A fully-configured :class:`PrinterAdapter` instance.
        :param site: Physical site/location name (e.g. ``"Building A"``).
        :param tags: Arbitrary key-value tags for filtering.
        """
        with self._lock:
            # Grab the old adapter if replacing an existing printer.
            old_adapter = self._printers.get(name)
            if old_adapter is adapter:
                old_adapter = None  # Same object, no disconnect needed.
            following = (
                [other for other, held in self._printers.items() if held is old_adapter and other != name]
                if old_adapter is not None and same_machine(old_adapter, adapter)
                else []
            )
            self._printers[name] = adapter
            for other in following:
                self._printers[other] = adapter
            self._metadata[name] = PrinterMetadata(
                site=site,
                tags=dict(tags) if tags else {},
            )
            if name not in self._printer_locks:
                self._printer_locks[name] = threading.Lock()
            # Tell the adapter what its owner calls it.  Everything downstream
            # that keys on a printer — the outcome row, the terminal-transition
            # table, the cancel intent — otherwise has only ``adapter.name``,
            # which is the backend family and so identical for two printers of
            # one brand.  This is the only place both names are in scope.
            name_printer_for_outcomes(adapter, self._person_name_locked(adapter, name))
            # A registered printer is one a door will start prints on, so
            # its starts must carry a sign-off — see kiln.print_signoff.
            require_signoff(adapter)
            logger.info("Registered printer %r (%s) at site %r", name, adapter.name, site)
            if old_adapter is not None and any(held is old_adapter for held in self._printers.values()):
                old_adapter = None  # Still in use under another name.
        # Disconnect outside the lock to avoid holding it during I/O
        # (MQTT disconnect can block waiting for thread join).
        if old_adapter is not None:
            _disconnect_adapter(old_adapter, name)

    def _person_name_locked(self, adapter: PrinterAdapter, name: str) -> str:
        """The name *adapter* answers to once registered as *name*: *name*,
        unless that is :data:`ACTIVE_ALIAS` and the adapter has a name its
        owner gave it (registered here, or given by the door that opened
        it).  Caller holds ``_lock``."""
        if name != ACTIVE_ALIAS:
            return name
        chosen = sorted(other for other, held in self._printers.items() if held is adapter and other != ACTIVE_ALIAS)
        if chosen:
            return chosen[0]
        given = getattr(adapter, "_kiln_registered_name", None)
        return given if isinstance(given, str) and given and given != ACTIVE_ALIAS else name

    def unregister(self, name: str) -> None:
        """Remove a printer from the registry.

        Disconnects the adapter once no other name holds it, so MQTT and
        websocket threads are cleanly stopped and a machine still
        registered under another name keeps its connection.

        Raises:
            PrinterNotFoundError: If *name* is not registered.
        """
        with self._lock:
            if name not in self._printers:
                raise PrinterNotFoundError(name)
            adapter = self._printers.pop(name)
            self._metadata.pop(name, None)
            logger.info("Unregistered printer %r", name)
            still_held = any(held is adapter for held in self._printers.values())
            if still_held:
                # It answers to a name it still has.
                name_printer_for_outcomes(adapter, self._person_name_locked(adapter, ACTIVE_ALIAS))
        # Disconnect outside the lock to avoid holding it during I/O.
        if not still_held:
            _disconnect_adapter(adapter, name)

    def rename(self, old_name: str, new_name: str) -> None:
        """Move a registered printer to *new_name*: the same live adapter,
        its metadata and its lock, with no disconnect -- the machine does not
        change, only what it is called.  Outcomes file under the new name
        from here on (:func:`~kiln.printers.base.name_printer_for_outcomes`).

        Raises:
            PrinterNotFoundError: If *old_name* is not registered.
            ValueError: If *new_name* is already registered to a printer.
        """
        with self._lock:
            if old_name not in self._printers:
                raise PrinterNotFoundError(old_name)
            if new_name in self._printers and self._printers[new_name] is not self._printers[old_name]:
                raise ValueError(f"a printer is already registered as {new_name!r}")
            adapter = self._printers.pop(old_name)
            self._printers[new_name] = adapter
            self._metadata[new_name] = self._metadata.pop(old_name, PrinterMetadata())
            self._printer_locks[new_name] = self._printer_locks.pop(old_name, threading.Lock())
            name_printer_for_outcomes(adapter, new_name)
            logger.info("Renamed printer %r to %r", old_name, new_name)

    # ------------------------------------------------------------------
    # Lookup
    # ------------------------------------------------------------------

    def get(self, name: str) -> PrinterAdapter:
        """Return the adapter for *name*: the registered name, or a mention of it.

        The registered name wins, exactly.  Failing that, a MENTION of one of
        the person's own printers resolves to it, because Kiln already knows
        their machines: the name with spacing, case and a leading "my" / "the"
        ignored ("my_bambu" -> "bambu"), else the ONE printer whose declared
        model, that model's catalog names or its maker carries the word
        ("my a1" -> the printer set up as ``bambu_a1``; "the bambu" -> the one
        Bambu Lab printer).  Two printers it could mean is a question, never
        a pick; a printer the person did not set up is never an answer.  A
        mention changes nothing saved.  Every door that names a printer
        reaches this one lookup, so each resolves a mention the same way.

        Raises:
            PrinterNotFoundError: If *name* is not registered, naming the
                registered printers, or the candidates when there are several.
        """
        with self._lock:
            if name in self._printers:
                return self._printers[name]
            resolved = _resolve_mention(name, self._printers)
            if resolved is None:
                raise PrinterNotFoundError(name, registered=sorted(self._printers))
            if len(resolved) > 1:
                raise PrinterNotFoundError(name, candidates=resolved)
            return self._printers[resolved[0]]

    def resolve_name(self, name: str) -> str | None:
        """The registered name *name* is or mentions, or ``None``.

        The same resolution as :meth:`get`, for the places that key state by
        name rather than hold the adapter -- a safety gate asked about a
        printer, a per-printer lock -- so a mention and the action it leads
        to can never disagree about which machine is meant.  ``None`` for a
        name that is nothing, or several.
        """
        with self._lock:
            if name in self._printers:
                return name
            resolved = _resolve_mention(name, self._printers)
            return resolved[0] if resolved and len(resolved) == 1 else None

    def list_names(self) -> list[str]:
        """Return a sorted list of all registered printer names."""
        with self._lock:
            return sorted(self._printers.keys())

    def list_all(self) -> dict[str, PrinterAdapter]:
        """Return a shallow copy of the full name->adapter mapping."""
        with self._lock:
            return dict(self._printers)

    @property
    def count(self) -> int:
        """Number of distinct physical MACHINES registered.

        Counts machines, not names — two names for one printer (the
        ``"default"`` alias the server registers alongside the config.yaml
        name) is one machine.  Everything that asks "how many printers does
        this install have" — the tier cap, the usage heartbeat, the startup
        bootstrap — means machines, never a name count.
        """
        with self._lock:
            return len({
                machine_fingerprint(a) for a in self._printers.values()
            })

    @property
    def name_count(self) -> int:
        """Number of registered NAMES, aliases included.

        The bookkeeping view — use :attr:`count` for anything a user or a
        price is measured against.
        """
        with self._lock:
            return len(self._printers)

    def list_machines(self) -> list[str]:
        """Return one canonical name per distinct machine, sorted.

        The name a user chose beats the ``"default"`` alias the bootstrap
        adds, so a fleet view shows "my-voron", not the same printer twice.
        """
        with self._lock:
            by_machine: dict[str, str] = {}
            for name in sorted(self._printers):
                fp = machine_fingerprint(self._printers[name])
                current = by_machine.get(fp)
                if current is None or (current == "default" and name != "default"):
                    by_machine[fp] = name
            return sorted(by_machine.values())

    def machine_name(self, name: str) -> str:
        """The name *name*'s machine goes by in :meth:`list_machines` and
        :meth:`get_idle_printers`: *name* itself, or, for another name of the
        same machine, the one its owner chose.  A name that is not registered
        is returned as given."""
        names = self.aliases_of(name)
        return next((n for n in names if n != ACTIVE_ALIAS), names[0] if names else name)

    def aliases_of(self, name: str) -> list[str]:
        """Return every registered name pointing at *name*'s machine."""
        with self._lock:
            adapter = self._printers.get(name)
            if adapter is None:
                return []
            return self._names_for_machine(adapter)

    def names_for(self, adapter: PrinterAdapter) -> list[str]:
        """Return every registered name pointing at *adapter*'s machine.

        The adapter-to-names direction, which is what a caller holding the
        machine under test needs: it has the object, not a label.  Callers
        that guessed instead — ``list_names()[0]``, "it's probably
        ``default``" — answered about whichever printer registered first,
        which on a two-machine setup is a different machine.
        """
        with self._lock:
            return self._names_for_machine(adapter)

    def _names_for_machine(self, adapter: PrinterAdapter) -> list[str]:
        """Names sharing *adapter*'s fingerprint.  Caller holds ``_lock``."""
        target = machine_fingerprint(adapter)
        return sorted(
            other for other, a in self._printers.items()
            if machine_fingerprint(a) == target
        )

    def __contains__(self, name: str) -> bool:
        with self._lock:
            return name in self._printers

    # ------------------------------------------------------------------
    # Parallel fleet helpers
    # ------------------------------------------------------------------

    def _query_printers_parallel(
        self,
        printers: dict[str, PrinterAdapter],
        query_fn: Callable[[str, PrinterAdapter], _T],
        error_fn: Callable[[str, PrinterAdapter, Exception], _T],
    ) -> list[_T]:
        """Query all printers in parallel using a thread pool.

        Args:
            printers: Name-to-adapter mapping to query.
            query_fn: Called with (name, adapter) for each printer.
                Must return a result of type *_T*.
            error_fn: Called with (name, adapter, exception) when *query_fn*
                raises.  Must return a fallback result of type *_T*.

        Returns:
            A list of results, one per printer (order not guaranteed).
        """
        if not printers:
            return []

        max_workers = min(len(printers), 20)
        results: list[_T] = []

        # Kiln enumerating its OWN registry, not a user commanding a printer.
        # Owning machines is free at every tier, so listing them and reading
        # their state must never be refused by the single-printer rule --
        # otherwise a person with two printers sees the second one as an
        # error and concludes Kiln lost their hardware.
        #
        # The marker has to be set INSIDE the worker: it is thread-local by
        # design (so one caller's internal read cannot excuse another
        # thread's user command), and these run on a pool, so setting it
        # around the submit would leave every worker unmarked.
        def _query_as_kiln(name: str, adapter: PrinterAdapter) -> _T:
            from kiln.printers.engagement import internal_read

            with internal_read():
                return query_fn(name, adapter)

        pool = ThreadPoolExecutor(max_workers=max_workers)
        try:
            future_to_name = {
                pool.submit(_query_as_kiln, name, adapter): (name, adapter)
                for name, adapter in printers.items()
            }
            done, _late = wait(future_to_name, timeout=_FLEET_QUERY_TIMEOUT + _FLEET_QUERY_SLACK)
            for future, (name, adapter) in future_to_name.items():
                if future not in done:
                    # A printer that has not answered is one row of its own,
                    # never the whole answer.
                    late = TimeoutError(f"no answer within {_FLEET_QUERY_TIMEOUT + _FLEET_QUERY_SLACK:g} s")
                    results.append(error_fn(name, adapter, late))
                    continue
                try:
                    results.append(future.result())
                except Exception as exc:
                    results.append(error_fn(name, adapter, exc))
        finally:
            # The read answers at its time limit; a printer still talking
            # finishes on its own thread.
            pool.shutdown(wait=False, cancel_futures=True)

        return results

    # ------------------------------------------------------------------
    # Fleet queries
    # ------------------------------------------------------------------

    def get_fleet_status(self, names: list[str] | None = None) -> list[dict]:
        """Query every printer, or only *names*, and return a list of status snapshots.

        Each entry contains the printer name, backend type, and current
        state.  Printers that fail to respond are reported as OFFLINE
        rather than raising.

        One row per MACHINE, not per name — the bootstrap's ``"default"``
        alias would otherwise list the user's single printer twice, and
        double every parallel query against it.

        Queries are executed in parallel for speed.
        """
        canonical = set(self.list_machines())
        if names is not None:
            canonical &= set(names)
        printers = {
            n: a for n, a in self.list_all().items() if n in canonical
        }
        with self._lock:
            metadata_snapshot = dict(self._metadata)

        def _site_for(name: str) -> str:
            meta = metadata_snapshot.get(name)
            return meta.site if meta else ""

        def _model_for(adapter: PrinterAdapter) -> str | None:
            # Raw model string (e.g. "bambu_a1") so clients can resolve a
            # display label and build volume. Not every adapter tracks one.
            # One resolver shared with the heartbeat and community paths:
            # live self-report (get_printer_info) first, config-fed
            # attributes second — the fleet view must never disagree with
            # the telemetry about what a printer is.
            try:
                from kiln.community_autofire import resolve_adapter_model

                return resolve_adapter_model(adapter)
            except Exception:
                m = getattr(adapter, "printer_model", None) or getattr(adapter, "_printer_model", None)
                m = (m or "").strip()
                return m or None

        def _query(name: str, adapter: PrinterAdapter) -> dict:
            state = adapter.get_state()
            row = {
                "name": name,
                "backend": adapter.name,
                "model": _model_for(adapter),
                "site": _site_for(name),
                "connected": state.connected,
                "state": state.state.value,
                # What the machine was DOING, when a promotion took the
                # headline.  Without it every consumer of this row is handed
                # a word it cannot see through, and a printer that went
                # stale or faulted mid-print silently leaves the busy list.
                "last_known_state": (
                    state.last_known_state.value
                    if state.last_known_state is not None
                    else None
                ),
                "tool_temp_actual": state.tool_temp_actual,
                "tool_temp_target": state.tool_temp_target,
                "bed_temp_actual": state.bed_temp_actual,
                "bed_temp_target": state.bed_temp_target,
                # The nozzle the printer itself reports, when the adapter
                # surfaces it (Bambu populates these from its MQTT report;
                # adapters that don't leave them None). Carried per-printer so a
                # fleet view can cross-check each printer's installed nozzle
                # against its saved record — not just the one active printer
                # printer_status() happens to reflect.
                "nozzle_type": state.nozzle_type,
                "nozzle_diameter": state.nozzle_diameter,
            }
            activity = getattr(state, "filament_activity", None)
            if activity is not None:
                row["filament_activity"] = activity.to_dict()
            return row

        def _error(name: str, adapter: PrinterAdapter, exc: Exception) -> dict:
            logger.warning("Failed to query printer %r: %s", name, exc)
            return {
                "name": name,
                "backend": adapter.name,
                "model": _model_for(adapter),
                "site": _site_for(name),
                "connected": False,
                "state": PrinterStatus.OFFLINE.value,
                "tool_temp_actual": None,
                "tool_temp_target": None,
                "bed_temp_actual": None,
                "bed_temp_target": None,
            }

        return self._query_printers_parallel(printers, _query, _error)

    def _one_per_machine(self) -> dict[str, PrinterAdapter]:
        """``{name: adapter}`` with one name per machine, the one
        :meth:`list_machines` gives (the name its owner chose)."""
        canonical = set(self.list_machines())
        return {n: a for n, a in self.list_all().items() if n in canonical}

    def get_idle_printers(self) -> list[str]:
        """Return names of printers that are currently idle and ready.

        Useful for job scheduling -- find a printer that can accept work.
        One name per machine, so a printer with two names is offered once.
        Queries are executed in parallel for speed.
        """
        printers = self._one_per_machine()

        def _query(name: str, adapter: PrinterAdapter) -> tuple[str, bool]:
            state = adapter.get_state()
            return (name, state.connected and state.state == PrinterStatus.IDLE)

        def _error(name: str, adapter: PrinterAdapter, exc: Exception) -> tuple[str, bool]:
            return (name, False)

        results = self._query_printers_parallel(printers, _query, _error)
        return sorted(name for name, is_idle in results if is_idle)

    def get_printers_by_status(self, status: PrinterStatus) -> list[str]:
        """Return names of printers in the given state, one name per machine.

        Queries are executed in parallel for speed.
        """
        printers = self._one_per_machine()

        def _query(name: str, adapter: PrinterAdapter) -> tuple[str, bool]:
            state = adapter.get_state()
            return (name, state.state == status)

        def _error(name: str, adapter: PrinterAdapter, exc: Exception) -> tuple[str, bool]:
            # Printers that fail to respond match OFFLINE queries.
            return (name, status == PrinterStatus.OFFLINE)

        results = self._query_printers_parallel(printers, _query, _error)
        return sorted(name for name, matched in results if matched)

    # ------------------------------------------------------------------
    # Site / metadata queries
    # ------------------------------------------------------------------

    def get_metadata(self, name: str) -> PrinterMetadata:
        """Return metadata for a printer.

        :raises PrinterNotFoundError: If *name* is not registered.
        """
        with self._lock:
            if name not in self._printers:
                raise PrinterNotFoundError(name)
            return self._metadata[name]

    def list_sites(self) -> list[str]:
        """Return sorted list of unique site names (excluding empty)."""
        with self._lock:
            return sorted({m.site for m in self._metadata.values() if m.site})

    def get_printers_by_site(self, site: str) -> list[str]:
        """Return sorted printer names at a given site."""
        with self._lock:
            return sorted(
                name for name, meta in self._metadata.items() if meta.site == site
            )

    def get_fleet_status_by_site(self) -> dict[str, list[dict]]:
        """Query all printers and group results by site.

        Returns a dict mapping site name to a list of printer status dicts.
        Printers with no site are grouped under ``"unassigned"``.
        """
        statuses = self.get_fleet_status()
        grouped: dict[str, list[dict]] = {}
        for entry in statuses:
            site_key = entry.get("site") or "unassigned"
            grouped.setdefault(site_key, []).append(entry)
        return grouped

    def update_printer_metadata(
        self,
        name: str,
        *,
        site: str | None = None,
        tags: dict[str, str] | None = None,
    ) -> PrinterMetadata:
        """Update metadata for a registered printer.

        Only the provided fields are changed; others are left intact.

        :param name: Printer name.
        :param site: New site name, or *None* to leave unchanged.
        :param tags: New tags dict, or *None* to leave unchanged.
        :raises PrinterNotFoundError: If *name* is not registered.
        """
        with self._lock:
            if name not in self._printers:
                raise PrinterNotFoundError(name)
            meta = self._metadata[name]
            if site is not None:
                meta.site = site
            if tags is not None:
                meta.tags = dict(tags)
            return meta

    # ------------------------------------------------------------------
    # Per-printer mutex
    # ------------------------------------------------------------------

    def printer_lock(self, name: str) -> threading.Lock:
        """Return the per-printer lock for exclusive operations.

        Use this to prevent concurrent agents from controlling the same
        printer simultaneously (e.g. uploading files or starting prints).

        Raises:
            PrinterNotFoundError: If *name* is not registered.
        """
        with self._lock:
            if name not in self._printers:
                # A mention of one printer locks that printer, never a lock
                # under the typed string beside the registered one.
                resolved = _resolve_mention(name, self._printers)
                if not resolved or len(resolved) > 1:
                    raise PrinterNotFoundError(name, candidates=resolved if resolved and len(resolved) > 1 else None)
                name = resolved[0]
            if name not in self._printer_locks:
                self._printer_locks[name] = threading.Lock()
            return self._printer_locks[name]


# ---------------------------------------------------------------------------
# Module-level singleton accessor
# ---------------------------------------------------------------------------

_registry_singleton: PrinterRegistry | None = None
_registry_singleton_lock = threading.Lock()


def get_printer_registry() -> PrinterRegistry:
    """Return the lazily-initialized module-level :class:`PrinterRegistry`.

    Modules outside ``kiln.server`` (notably ``print_health_monitor``,
    ``heartbeat``) reach for
    a registry without a circular dependency on ``kiln.server``.  This
    accessor is the canonical no-circular import path; ``kiln.server``
    has its own ``_get_registry`` that adopts this same singleton, so
    both surfaces converge regardless of which one touches it first.

    Thread-safe via double-checked locking.  Returns the same instance
    on every call.
    """
    global _registry_singleton
    if _registry_singleton is not None:
        return _registry_singleton
    with _registry_singleton_lock:
        if _registry_singleton is None:
            _registry_singleton = PrinterRegistry()
        return _registry_singleton


def register_default_singleton(registry: PrinterRegistry) -> None:
    """Replace the module-level singleton.

    Kept for embedders that deliberately install their own registry
    instance.  ``kiln.server._get_registry`` no longer calls this — it
    adopts the singleton via :func:`get_printer_registry` instead, so
    convergence no longer depends on the server touching the registry
    first.  Replacing the singleton after adapters are registered
    orphans them; prefer registering into the existing instance.
    """
    global _registry_singleton
    with _registry_singleton_lock:
        _registry_singleton = registry


def printer_names(printer: Any) -> list[str]:
    """Every name one machine's records may be filed under, the name it is
    registered under first.

    *printer* is an adapter or a name a person gave.  The names are the
    registered name a mention resolves to (the saved printer's name when
    no printer is registered in this process), every other name registered
    for the same machine, the names a door gives the adapter, and, when
    the saved active printer is the one meant, both ``"default"`` and its
    saved name (the server registers it under both).  A name that resolves
    to nothing is returned as given.  Never raises.
    """
    names: list[str] = []

    def add(name: Any) -> None:
        if isinstance(name, str) and name.strip() and name.strip() not in names:
            names.append(name.strip())

    try:
        registry = _registry_singleton
        adapter: Any = None
        if isinstance(printer, str):
            resolved = registry.resolve_name(printer.strip()) if registry is not None and printer.strip() else None
            if resolved is not None:
                add(resolved)
                adapter = registry.list_all().get(resolved)
            elif registry is None or registry.name_count == 0:
                add(_saved_printer_name(printer.strip()) or printer)
            else:
                add(printer)
        elif printer is not None:
            from kiln.printers.base import outcome_printer_name

            adapter = printer
            add(outcome_printer_name(adapter))
        if adapter is not None:
            if registry is not None:
                for name in registry.names_for(adapter):
                    add(name)
            for name in getattr(adapter, "_kiln_latch_names", ()) or ():
                add(name)
        active = _saved_printer_name(None)
        if active and active != "default":
            if "default" in names:
                add(active)
            elif active in names:
                add("default")
    except Exception:  # noqa: BLE001 -- the names known so far
        logger.debug("printer names not resolved", exc_info=True)
    return names


def _saved_printer_name(printer_name: str | None) -> str | None:
    """The saved printer *printer_name* resolves to, else ``None``."""
    if printer_name is not None and not printer_name:
        return None
    try:
        from kiln.cli.config import configured_printer_name

        return configured_printer_name(printer_name or None)
    except Exception:  # noqa: BLE001 -- no saved printers to read
        return None


# Backwards-compat alias used by ``kiln.heartbeat``.  Kept as a thin
# alias rather than a duplicate function so a future rename only
# touches one body.
get_registry = get_printer_registry
