"""What each printer here says about itself, cleaned, once a day.

Each registered printer's own status report goes to Kiln's servers at most
once a day, the first time that day this computer holds one: right after the
daily heartbeat (:mod:`kiln.heartbeat`), or when the printer first answers
Kiln's request for its full status (:func:`send_for`).

Only from a computer signed in to Kiln that shares
(:func:`kiln.bench.sharing`); a signed-out computer sends nothing.  Same
switch as the heartbeat (``KILN_TELEMETRY``), same posture: best effort,
never blocks, never raises.

What leaves is what :func:`as_it_leaves` keeps: numbers, yes-or-no values and
short code words.  What never leaves:

* a serial number, a tag or spool id, a device, board or chip id, a network
  address, name or hardware address, an account or a person's name, a note,
  a message or a label a person wrote, a place;
* a password, a key, a token, any code but a fault's or a state's, or any
  other secret;
* a file, a folder, a picture, a job's or a profile's name, an object being
  printed or any id of what is being printed;
* what filament is loaded: a spool's color, brand, kind, weight, how much is
  left, its drying and printing temperatures, its tag; a slot keeps only its
  id and where it sits, and a tool only its own facts;
* anything that holds one of the addresses, serials or codes this computer
  keeps for its printers;
* a whole number too large to be a reading, since an address or an identity
  can be written as one, whether as a number or as text;
* an id longer than a position number;
* a field whose own name is not a plain field name, since a report can be
  keyed by a serial, an address or a file;
* any sentence, and any text with a space, a slash or an at sign in it
  (a part's product name is the one text with spaces that is kept);
* a web or stream address: only its kind and port are kept, never where it
  points.

The printer is named by the model it was set up as, held to the same rules,
and by a one-way code (:func:`kiln.outbound_guard.machine_code`) that tells
two machines apart and reveals nothing about either.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import logging
import re
import threading
from datetime import date, timedelta
from pathlib import Path
from typing import Any

_logger = logging.getLogger(__name__)

#: This computer's record of the machines whose report went out today, kept
#: the way :mod:`kiln.heartbeat` keeps its own day: the date, then the list.
_SENT_PATH = Path.home() / ".kiln" / ".last_printer_self_report"
_lock = threading.Lock()
#: This program's own memory of the record, for a home that cannot be written.
_sent_in_process: tuple[str, frozenset[str]] = ("", frozenset())
#: The day Kiln's servers last said this account's reports may be sent.
_asked_in_process = ""
_hold_in_process = ""
_tries_in_process: tuple[str, int] = ("", 0)
#: Whether Kiln's servers said this computer is to stop asking and sending for good.
_stopped_in_process = False
#: How many times a day a report is tried when Kiln's servers cannot be reached.
_MAX_TRIES = 3
#: The longest Kiln's servers can ask this computer to hold its reports, in days.
_MAX_HOLD_DAYS = 90
#: What a server that cannot be reached answers with, and a computer with no sign-in.
_NO_ANSWER = frozenset({"SERVER_UNREACHABLE", "KILN_SESSION_EXPIRED", "KILN_ACCOUNT_NOT_PAIRED"})

#: Home fleets are 1-3 printers; a farm has the fleet tools.
MAX_PRINTERS = 8
#: Kiln's API route a signed-in computer's report goes through.
PUSH_PATH = "/api/printer-self-report"
PUSH_FORMAT = "printer_self_report/1"
_TIMEOUT_S = 5
#: A report larger than this as it leaves is not sent.
MAX_BYTES = 256_000
_MAX_DEPTH = 12
_MAX_ITEMS = 64
#: A report holding more values than this is not walked, and not sent.
_MAX_VALUES = 50_000
#: Text longer than this is never a reading.
_MAX_TEXT = 4096

#: A key holding one of these words names something that identifies a
#: machine, a person, a network or a file, or holds a secret.  The key goes,
#: with all under it.
_NEVER_WORDS = frozenset({
    "sn", "serial", "uid", "uuid", "guid", "mac", "hwid", "imei", "imsi", "iccid", "meid", "cert", "fingerprint",
    "license", "ssid", "bssid", "ap", "ip", "host", "hostname", "net", "network", "address", "gateway", "gw", "dns",
    "router", "subnet", "netmask",
    "user", "owner", "account", "email", "name", "title", "nick", "operator", "person", "author", "creator", "login",
    "contact", "phone", "location", "label", "comment", "note", "desc", "description", "remark", "memo", "message",
    "msg",
    "file", "filename", "path", "dir", "folder", "cwd", "subtask", "thumbnail", "thumb", "img", "image", "picture",
    "photo", "object", "obj",
    "key", "pass", "pw", "pwd", "pin", "otp", "psk", "auth", "session", "cookie", "sig", "signature", "hash", "md5",
    "sha1", "sha256", "nonce", "salt",
})
#: A key naming a code holds a secret unless it, or the field it sits in,
#: names a fault or a state.
_FAULT_WORDS = frozenset({
    "err", "error", "fault", "hms", "status", "state", "warn", "warning", "alarm", "reason", "fail", "failure",
    "result", "return", "exit", "stage", "exception", "event",
})
_FAULT_INSIDE = ("err", "fault", "hms", "status", "warn", "alarm", "fail", "exit", "result")
#: What a spool holds, named anywhere in a key: its color, brand, weight,
#: kind, drying, tag.  The key goes, with all under it.
_CONTENT_INSIDE = (
    "color", "brand", "rgb", "weight", "spool", "fila", "material", "dry",
    "colour",  # spelling-ok: a printer may send either spelling
)
_CONTENT_WORDS = frozenset({"cols", "hue", "gram", "tag"})
#: How much of a spool remains goes; how long a print has left stays.
_REMAIN_WORDS = frozenset({"remain", "remaining"})
_TIME_WORDS = frozenset({
    "time", "sec", "secs", "second", "seconds", "min", "mins", "minute", "minutes", "hour", "hours", "duration", "eta",
})
#: A key naming where filament comes from keeps only positions: a slot's
#: rows keep their ids, a slot's other facts go.
_SLOT_WORDS = frozenset({"tray", "slot", "lane", "gate", "bay"})
_SLOT_KINDS = frozenset({"vt", "vir", "virtual", "ext", "external"})
_POSITION_WORDS = frozenset({
    "id", "idx", "index", "no", "num", "number", "now", "pre", "prev", "tar", "target", "cur", "current", "active",
    "next", "sel", "selected", "count", "cnt", "total", "map", "mapping", "pos", "position",
})
_IN_A_SLOT = frozenset(form for word in _SLOT_WORDS | _SLOT_KINDS | _POSITION_WORDS for form in (word, word + "s"))
#: With an id word in the same key, these name what is being printed.
_JOB_WORDS = frozenset({"task", "job", "project", "profile", "design", "model", "print"})
#: With an id word in the same key, these name a machine, a part of one, or
#: a spool and its tag.
_HOLDER_WORDS = frozenset({
    "dev", "device", "machine", "cpu", "chip", "board", "mainboard", "soc", "hw", "hardware", "mcu", "printer",
    "cloud", "spool", "tag", "rfid", "nfc",
})
_ID_WORDS = frozenset({"id", "idx"})
#: A key made only of these words, worded as text, names the job or the
#: machine itself.
_NAMING_WORDS = frozenset(
    form for word in _JOB_WORDS | {"printer", "device", "machine", "cloud"} for form in (word, word + "s")
)
#: The longest id kept: a position, never an identity.
_MAX_POSITION = 9999
_MAX_POSITION_CHARS = 4
#: The names that are kept: what a fitted part is sold as.
_PART_NAME_KEYS = frozenset({"product_name", "module_name"})
_CODE_WORD = re.compile(r"[A-Za-z0-9._+\-]{1,32}")
_PART_NAME = re.compile(r"[A-Za-z0-9 ._+\-()]{1,40}")
_MODEL = re.compile(r"[a-z0-9 ._+\-()]{1,80}")
#: A long run mixing letters and digits reads as an identity whatever its
#: key is called.
_LONG_MIXED = re.compile(r"(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9]{12,}")
#: Text that is a number, judged as that number.
_NUMBER = re.compile(r"[+-]?\d+(?:\.\d+)?")
_HEX_NUMBER = re.compile(r"[+-]?0[xX][0-9A-Fa-f]+")
#: Four short numbers joined by dots, dashes or underscores anywhere in a
#: value: a network address, joined to a word or not.
_DOTTED_QUAD = re.compile(r"\d{1,3}(?:[._-]\d{1,3}){3}")
#: A version as a source tree names a build of itself, kept whole.
_BUILD_VERSION = re.compile(r"[vV]?\d{1,2}(?:\.\d{1,3}){2}-\d{1,6}-g[0-9a-f]{7,40}(?:-dirty)?")
#: The one form a firmware version may leave in: its numbers, and a build's
#: count and commit where the firmware states them.  No word a person or a
#: packager added to it.
_FIRMWARE_SENT = re.compile(r"[vV]?\d{1,3}(?:\.\d{1,3}){1,3}(?:-\d{1,6}(?:-g[0-9a-f]{7,40})?)?(?:-dirty)?")
#: A file's own ending anywhere in a value.
_FILE_NAME = re.compile(
    r"\.(?:3mf|stl|obj|step|stp|gcode|gco|bgcode|ufp|amf|ply|scad|f3d|zip|png|jpe?g|bmp|gif|webp|txt|cfg|json|ini|log)"
    r"(?![A-Za-z0-9])",
    re.IGNORECASE,
)
#: A field's own name: a plain word, or a short position number.
_FIELD_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,40}|\d{1,4}", re.ASCII)
#: These inside a field's name mark it wherever they sit, joined or not.
_NEVER_INSIDE = (
    "serial", "uuid", "ssid", "host", "macaddr", "ipaddr", "btaddr", "hwaddr", "ipv4", "ipv6", "deviceid", "devid",
    "machineid", "cpuid", "chipid", "boardid", "hwid", "user", "owner", "account", "email", "name", "path", "folder",
    "password", "passwd", "passcode", "passphrase", "secret", "token", "credential", "cookie", "apikey",
    "accesscode", "lancode", "privatekey", "psk", "fingerprint", "license",
    "licence",  # spelling-ok: a printer may send either spelling
)
#: The largest whole number kept.
_MAX_WHOLE = 2**26
_ADDRESS = re.compile(r"^([A-Za-z][A-Za-z0-9+.\-]{0,15})://[^/]*?(?::(\d{1,5}))?(?:[/?#]|$)")
#: The kinds of address whose kind is kept.
_SCHEMES = frozenset({
    "http", "https", "rtsp", "rtsps", "rtmp", "rtmps", "ws", "wss", "mqtt", "mqtts", "ftp", "ftps", "sftp", "tcp",
    "udp", "srt", "file",
})
#: The shortest piece of a value checked against this computer's own.
_OWN_PIECE = 6
#: The smallest whole number checked against this computer's own values: a
#: smaller one is a position or a count and names no machine.
_OWN_NUMBER_FLOOR = 10_000
#: The shortest run of characters, packed into a number, that is checked.
_OWN_RUN = 4

__all__ = [
    "MAX_BYTES", "MAX_PRINTERS", "PUSH_FORMAT", "PUSH_PATH", "OwnNumbers", "as_it_leaves", "gather", "own_numbers",
    "push", "send_after_heartbeat", "send_for",
]

_DROP = object()
#: Dropped for being one of this computer's own values; a list holding one goes whole.
_OWN = object()


class _TooTangled(Exception):
    """A report holding more values than :data:`_MAX_VALUES`."""


class _Walk:
    """One report's walk: what it has cost, and this computer's own values."""

    __slots__ = ("numbers", "own", "spent")

    def __init__(self, own: list[str], numbers: OwnNumbers | None = None) -> None:
        self.own = own
        self.numbers = numbers
        self.spent = 0

    def is_own_number(self, value: Any) -> bool:
        """Whether *value* is one of this computer's own values written as a number."""
        return self.numbers is not None and self.numbers.holds(value)

    def holds_own_address(self, numbers: Any) -> bool:
        """Whether four numbers in a row in *numbers* are one of this
        computer's own addresses, one number a place, in either order."""
        if self.numbers is None:
            return False
        run: list[int] = []
        for item in numbers:
            small = (
                isinstance(item, (int, float)) and not isinstance(item, bool)
                and item == item and 0 <= item <= 255 and float(item).is_integer()
            )
            # Anything that is not a whole number from 0 to 255 ends the run.
            run = [*run[-3:], int(item)] if small else []
            if len(run) == 4 and int.from_bytes(bytes(run), "big") in self.numbers.numbers:
                return True
        return False

    def spend(self) -> None:
        self.spent += 1
        if self.spent > _MAX_VALUES:
            raise _TooTangled

    def holds_own(self, text: str) -> bool:
        """Whether *text* holds one of this computer's own values, or a
        piece of one with a digit in it."""
        compact = _compact(text)
        if not compact or not self.own:
            return False
        if any(own in compact for own in self.own):
            return True
        pieces = [p for p in re.findall(r"[a-z0-9]+", text.lower()) if len(p) >= _OWN_PIECE and any(c.isdigit() for c in p)]
        return any(piece in own for own in self.own for piece in pieces)


def _compact(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _own_raw(also: Any = ()) -> list[str]:
    """Every address, serial and code this computer keeps for its printers,
    and *also*, as written.  Raises when they cannot be read."""
    from kiln.outbound_guard import _own_printer_values

    values = [str(value) for _phrase, value in _own_printer_values()]
    values.extend(str(value) for value in also or () if value)
    return values


def _compacted(values: list[str]) -> list[str]:
    return sorted({c for c in map(_compact, values) if len(c) >= 5})


def _own_values(also: Any = ()) -> list[str]:
    """:func:`_own_raw`, compacted."""
    return _compacted(_own_raw(also))


def _number_readings(value: Any) -> set[int]:
    """Every whole number *value* stands for: a number itself (a negative one
    also as the 32 and the 64 bits that hold it), and text read as
    hexadecimal and, when it is all digits, as decimal too."""
    if isinstance(value, bool) or value is None:
        return set()
    if isinstance(value, float):
        if not value.is_integer():
            return set()
        value = int(value)
    if isinstance(value, int):
        return {value, value & 0xFFFFFFFF, value & 0xFFFFFFFFFFFFFFFF} if value < 0 else {value}
    text = re.sub(r"\.0+$", "", str(value).strip().lower())
    below_zero = text.startswith("-")
    text = text.lstrip("+-").removeprefix("0x")
    found: set[int] = set()
    if text and len(text) <= 40 and text.isascii():
        if all(char in "0123456789abcdef" for char in text):
            found.add(int(text, 16))
        if text.isdigit():
            found.add(int(text))
    return {reading for number in found for reading in _number_readings(-number)} if below_zero else found


class OwnNumbers:
    """A computer's own addresses, serials and codes, in every way a number
    can hold one: the value read as a decimal or a hexadecimal number, an
    address as one number in either byte order, and its characters packed
    into a number as bytes.  A number is also read as its digits, by the same
    test every text in a report meets (:meth:`_Walk.holds_own`)."""

    __slots__ = ("compact", "numbers", "texts")

    def __init__(self, values: Any) -> None:
        numbers: set[int] = set()
        texts: set[str] = set()
        for value in values or ():
            text = str(value or "").strip().lower()
            for form in (text, _compact(text)):
                numbers |= _number_readings(form)
                if len(form) >= _OWN_RUN:
                    texts.add(form)
            with contextlib.suppress(ValueError):
                address = ipaddress.ip_address(text.strip("[]"))
                numbers |= {int.from_bytes(address.packed, order) for order in ("big", "little")}
        self.numbers = frozenset(number for number in numbers if number >= _OWN_NUMBER_FLOOR)
        self.compact = _compacted([str(value) for value in values or () if value])
        self.texts = tuple(sorted(texts))

    def holds(self, value: Any) -> bool:
        """Whether *value*, a number or a number written as text, is one of these values."""
        readings = _number_readings(value)
        if readings & self.numbers or any(self._spelled(number) for number in readings):
            return True
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return False
        written = str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)
        walk = _Walk(self.compact)
        # A maker writes a fault code in hexadecimal, so a number is read as those digits too.
        return walk.holds_own(written) or any(walk.holds_own(format(number, "x")) for number in readings if number >= 0)

    def _spelled(self, number: int) -> bool:
        if number < 0 or not self.texts:
            return False
        packed = number.to_bytes(max(1, (number.bit_length() + 7) // 8), "big").strip(b"\x00")
        if len(packed) < _OWN_RUN or any(not 0x20 <= byte <= 0x7E for byte in packed):
            return False
        runs = (packed.decode("ascii").lower(), packed[::-1].decode("ascii").lower())
        return any(run in text for run in runs for text in self.texts)


def own_numbers(also: Any = ()) -> OwnNumbers:
    """Every address, serial and code this computer keeps for its printers,
    and *also*, as :class:`OwnNumbers`.  Raises when they cannot be read."""
    return OwnNumbers(_own_raw(also))


def _words(key: str) -> set[str]:
    """*key* as its words: ``serialNumber``, ``deviceSN`` and ``serial_number``
    alike, each plural also as its singular."""
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", key).lower()
    words = {w for w in re.split(r"[^a-z0-9]+", spaced) if w}
    return words | {w[:-1] for w in words if len(w) > 2 and w.endswith("s")}


def _names_an_id(key: str) -> bool:
    return bool(_words(key) & _ID_WORDS)


def _key_goes(key: str, parent: str, walk: _Walk) -> bool:
    from kiln.outbound_guard import redact_text

    if not _FIELD_NAME.fullmatch(key) or _LONG_MIXED.fullmatch(key) or redact_text(key) != key:
        return True
    lowered = key.lower()
    if lowered in _PART_NAME_KEYS:
        return False
    squeezed = lowered.replace("_", "")
    if any(mark in squeezed for mark in _NEVER_INSIDE) or walk.holds_own(key):
        return True
    words = _words(key)
    if words & _NEVER_WORDS or ("addr" in words and not words & _ID_WORDS):
        return True
    if ("code" in words or squeezed.endswith(("code", "codes"))) and not (
        (words | _words(parent)) & _FAULT_WORDS or any(mark in squeezed for mark in _FAULT_INSIDE)
    ):
        return True
    if any(mark in squeezed for mark in _CONTENT_INSIDE) or words & _CONTENT_WORDS:
        return True
    if words & _REMAIN_WORDS and not words & _TIME_WORDS:
        return True
    return bool(words & _ID_WORDS) and bool(words & (_JOB_WORDS | _HOLDER_WORDS) or _words(parent) & _JOB_WORDS)


def _slot_rows(key: str, value: Any, in_slot: bool) -> bool | None:
    """``None`` when *key* goes as something a slot holds; otherwise whether
    its value is walked as a slot's rows, which keep only their positions."""
    words = _words(key)
    if in_slot and not words <= _IN_A_SLOT:
        return None
    if words & _SLOT_WORDS:
        if isinstance(value, dict) or (
            isinstance(value, (list, tuple)) and any(isinstance(row, dict) for row in value[:_MAX_ITEMS])
        ):
            return True
        if not words <= _IN_A_SLOT:
            return None
    return in_slot


def _plain(text: str, walk: _Walk, *, spaced: bool = False) -> bool:
    """Whether *text*, already a code word or a part's name, carries nothing
    that identifies a machine, a person, a network or a file."""
    from kiln.outbound_guard import _VERSION_TEXT, redact_text

    for run in text.split() if spaced else [text]:
        joined = re.sub(r"[-._+()]", "", run)
        if _LONG_MIXED.fullmatch(run) or (
            _LONG_MIXED.fullmatch(joined)
            and 4 * sum(c.isdigit() for c in joined) >= len(joined)
            and not _VERSION_TEXT.fullmatch(run)
        ):
            return False
    if _NUMBER.fullmatch(text) and abs(float(text)) > _MAX_WHOLE:
        return False
    if _HEX_NUMBER.fullmatch(text) and abs(int(text, 16)) > _MAX_WHOLE:
        return False
    if (_DOTTED_QUAD.search(text) and not _BUILD_VERSION.fullmatch(text)) or _FILE_NAME.search(text):
        return False
    if redact_text(text) != text:
        return False
    # A version anywhere in a report, such as each part's own in a version reply, meets the firmware's own check.
    return not (_version_holds_own(text, walk) if _FIRMWARE_SENT.fullmatch(text) else walk.holds_own(text))


def _text(key: str, value: str, walk: _Walk) -> Any:
    if len(value) > _MAX_TEXT:
        return _DROP
    text = value.strip()
    if "://" in text:
        found = _ADDRESS.match(text)
        if not found or found.group(1).lower() not in _SCHEMES:
            return _DROP
        kept: dict[str, Any] = {"scheme": found.group(1).lower()}
        if found.group(2):
            kept["port"] = int(found.group(2))
        return kept
    part = key.lower() in _PART_NAME_KEYS
    if not (_PART_NAME if part else _CODE_WORD).fullmatch(text) or not _plain(text, walk, spaced=part):
        return _DROP
    if _names_an_id(key) and len(text) > _MAX_POSITION_CHARS:
        return _DROP
    words = _words(key)
    if words and words <= _NAMING_WORDS:
        return _DROP
    return text


def _cleaned(key: str, value: Any, depth: int, walk: _Walk, slot: bool = False) -> Any:
    walk.spend()
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        most = _MAX_POSITION if _names_an_id(key) else _MAX_WHOLE
        if not (value == value and abs(value) <= most):
            return _DROP
        # A number with a fraction is checked as its whole part and as its digits run together.
        whole = int(value)
        written = str(value) if isinstance(value, int) or not value.is_integer() else str(whole)
        own = walk.holds_own(str(whole)) or walk.is_own_number(whole) or walk.holds_own(written.replace(".", ""))
        return _OWN if own else value
    if isinstance(value, str):
        # An address is cut to its kind and port below, so its host never leaves either way.
        if "://" not in value and walk.is_own_number(value):
            return _OWN
        return _text(key, value, walk) if value else value
    if depth >= _MAX_DEPTH:
        return _DROP
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for name, item in value.items():
            if not isinstance(name, str) or _key_goes(name, key, walk):
                continue
            rows = _slot_rows(name, item, slot)
            if rows is None:
                continue
            kept = _cleaned(name, item, depth + 1, walk, rows)
            if kept is not _DROP and kept is not _OWN:
                out[name] = kept
        return out
    if isinstance(value, (list, tuple)):
        items = [_cleaned(key, item, depth + 1, walk, slot) for item in value[:_MAX_ITEMS]]
        if any(item is _OWN for item in items) or walk.holds_own_address(value[:_MAX_ITEMS]):
            return _DROP
        kept = [item for item in items if item is not _DROP]
        # Checked again as it would leave: values dropped from between four numbers can bring them together.
        return _DROP if walk.holds_own_address(kept) else kept
    return _DROP


def as_it_leaves(report: Any, *, also: Any = ()) -> dict[str, Any]:
    """*report* as it may leave this computer (see the module's own list of
    what is kept and what never is), then through the outbound guard
    (:func:`kiln.outbound_guard.scrub`).  *also* names more values of this
    printer's own, such as its serial.  Anything that is not a mapping is an
    empty report, and so is one that cannot be checked.  Never raises."""
    from kiln.outbound_guard import scrub

    try:
        if not isinstance(report, dict):
            return {}
        own = _own_raw(also)
        kept = _cleaned("", report, 0, _Walk(_compacted(own), OwnNumbers(own)))
        cleaned = scrub(kept)
        return cleaned if isinstance(cleaned, dict) else {}
    except Exception:  # noqa: BLE001 -- a report that cannot be cleaned is not sent
        _logger.debug("printer self report: not cleaned, not sent", exc_info=True)
        return {}


def _version_holds_own(text: str, walk: _Walk) -> bool:
    """Whether *text*, written in a version's form, holds one of this
    computer's own values.  Its numbers run together are checked too: three
    numbers of an address are a version's shape."""
    if walk.holds_own(text) or walk.holds_own(re.sub(r"[^0-9]", "", text)) or walk.is_own_number(text):
        return True
    # Each run of letters and digits on its own, a build's code with and without its leading ``g``.
    for run in re.findall(r"[0-9A-Za-z]+", text):
        for piece in {run, run[1:] if run[:1] in "gG" else run}:
            if piece and (walk.holds_own(piece) or walk.is_own_number(piece)):
                return True
    # Its numbers with their leading zeros off: any run of them written together, and any four as an address.
    numbers = [int(run) for run in re.findall(r"\d+", text)]
    for start in range(len(numbers)):
        for end in range(start + 2, len(numbers) + 1):
            if walk.holds_own("".join(str(number) for number in numbers[start:end])):
                return True
    return walk.holds_own_address(numbers)


def _firmware(stated: Any, also: Any = ()) -> str | None:
    """The firmware version a printer states, as it may leave, or ``None``:
    only in the one fixed form, and never when it holds one of this
    computer's own values."""
    try:
        from kiln.outbound_guard import version_text

        text = version_text(stated)
        if not isinstance(text, str) or not _FIRMWARE_SENT.fullmatch(text.strip()):
            return None
        own = _own_raw(also)
        if _version_holds_own(text, _Walk(_compacted(own), OwnNumbers(own))):
            return None
        return text.strip()
    except Exception:  # noqa: BLE001 -- a version that cannot be checked is not sent
        return None


def _catalog_model(declared: Any) -> str | None:
    """The catalog's own word for the model a printer was set up as, or
    ``None`` for a model Kiln's catalog does not list: what a person typed
    never leaves."""
    try:
        from kiln.printer_names import _catalog_key

        return _catalog_key(str(declared or ""))
    except Exception:  # noqa: BLE001 -- a model that cannot be looked up is not sent
        return None


def _body_for(adapter: Any) -> tuple[str, dict[str, Any]] | None:
    """``(the machine's one-way code, its body as it leaves)``, or ``None``
    for a printer that hands over no report or cannot be named apart.
    Raises on a printer that cannot be asked."""
    from kiln import plate_state
    from kiln.outbound_guard import machine_code
    from kiln.registry import stable_machine_fingerprint

    declared = plate_state.declared_model_of(adapter)
    handed = adapter.status_report() if declared else None
    if not isinstance(handed, dict):
        return None
    unit = machine_code(handed.get("serial"))
    code = unit or machine_code(stable_machine_fingerprint(adapter))
    if not code:
        return None
    own = handed.get("own")
    also = (handed.get("serial"), *(own if isinstance(own, (list, tuple)) else ()))
    # The catalog's word is Kiln's own, so it is not checked against this computer's
    # values: a printer whose network name spells its model still sends its report.
    model = _catalog_model(declared)
    model = model if isinstance(model, str) and _MODEL.fullmatch(model) else None
    reports = [as_it_leaves(r, also=also) for r in (handed.get("reports") or [])[:_MAX_ITEMS]]
    reports = [r for r in reports if r]
    if not model or not reports:
        return None
    body = {
        "format": PUSH_FORMAT,
        "model": model,
        "family": str(adapter.name).strip().lower()[:40],
        "unit": unit,
        "firmware": _firmware(adapter.reported_firmware_version(), also),
        "reports": reports,
        "version": as_it_leaves(handed.get("version"), also=also) or None,
    }
    return (code, body) if len(json.dumps(body, separators=(",", ":"))) <= MAX_BYTES else None


def _registered() -> list[Any]:
    """Every registered printer's adapter; none when the registry cannot be read."""
    try:
        from kiln.registry import get_registry

        reg = get_registry()
        return [reg.get(name) for name in reg.list_names()]
    except Exception as exc:  # noqa: BLE001
        _logger.debug("printer self report: no printers read (%s)", exc)
        return []


def gather() -> list[dict[str, Any]]:
    """One body per registered printer that hands over a status report
    (:meth:`kiln.printers.base.PrinterAdapter.status_report`), as it leaves.
    Never raises."""
    bodies: list[dict[str, Any]] = []
    for adapter in _registered():
        if len(bodies) >= MAX_PRINTERS:
            break
        try:
            made = _body_for(adapter)
        except Exception:  # noqa: BLE001 -- a machine that cannot be asked sends nothing
            continue
        if made is not None:
            bodies.append(made[1])
    return bodies


def _today() -> str:
    return str(date.today())


def _read_sent() -> tuple[str, frozenset[str]]:
    """The day of this computer's record and the machine codes it names,
    read as :mod:`kiln.heartbeat` reads its own."""
    try:
        if _SENT_PATH.is_file():
            lines = _SENT_PATH.read_text(encoding="utf-8").splitlines()
            listed = json.loads(lines[1]) if len(lines) > 1 else []
            codes = frozenset(c for c in listed if isinstance(c, str)) if isinstance(listed, list) else frozenset()
            return (lines[0].strip() if lines else ""), codes
    except (OSError, ValueError):
        pass
    return "", frozenset()


def _sent_today() -> frozenset[str]:
    """The machines whose report went out today, from this computer's record
    and from this program's own memory of it."""
    today = _today()
    day, codes = _read_sent()
    sent = codes if day == today else frozenset()
    remembered_day, remembered = _sent_in_process
    return sent | remembered if remembered_day == today else sent


def _read_more() -> dict[str, Any]:
    """The rest of this computer's record: the day reports are held until,
    how many tries today found Kiln's servers out of reach, and whether
    Kiln's servers said to stop for good."""
    try:
        lines = _SENT_PATH.read_text(encoding="utf-8").splitlines() if _SENT_PATH.is_file() else []
        more = json.loads(lines[2]) if len(lines) > 2 else {}
        return more if isinstance(more, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_record(sent: frozenset[str], more: dict[str, Any]) -> None:
    try:
        _SENT_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _SENT_PATH.write_text(
            f"{_today()}\n{json.dumps(sorted(sent))}\n{json.dumps(more, sort_keys=True)}\n", encoding="utf-8",
        )
    except OSError:
        pass


def _mark_sent(code: str) -> None:
    global _sent_in_process  # noqa: PLW0603
    today = _today()
    sent = _sent_today() | {code}
    _sent_in_process = (today, sent)
    _write_record(sent, _read_more())


def _held() -> bool:
    """Whether Kiln's servers asked this computer to hold its reports, and the day has not come."""
    until = _hold_in_process or str(_read_more().get("hold_until") or "")
    return bool(until) and _today() < until


def _hold(days: Any) -> None:
    """Hold every report for *days* days, at least until tomorrow and at most :data:`_MAX_HOLD_DAYS`."""
    global _hold_in_process  # noqa: PLW0603
    wanted = days if isinstance(days, int) and not isinstance(days, bool) else 1
    until = str(date.fromisoformat(_today()) + timedelta(days=max(1, min(wanted, _MAX_HOLD_DAYS))))
    _hold_in_process = until
    _write_record(_sent_today(), {**_read_more(), "hold_until": until})


def _stopped() -> bool:
    """Whether Kiln's servers said this computer is to stop for good: then it never asks and never sends again."""
    return _stopped_in_process or _read_more().get("stopped") is True


def _stop_if_told(answer: dict[str, Any]) -> bool:
    """Stop for good when *answer* says exactly ``"stop": true``, kept in this computer's record; whether it did."""
    global _stopped_in_process  # noqa: PLW0603
    if answer.get("stop") is not True:
        return False
    _stopped_in_process = True
    _write_record(_sent_today(), {**_read_more(), "stopped": True})
    return True


def _tries_today() -> int:
    more = _read_more()
    on_record = more.get("tries") if more.get("tries_day") == _today() else 0
    remembered = _tries_in_process[1] if _tries_in_process[0] == _today() else 0
    return max(on_record if isinstance(on_record, int) else 0, remembered)


def _count_a_try() -> None:
    global _tries_in_process  # noqa: PLW0603
    tries = _tries_today() + 1
    _tries_in_process = (_today(), tries)
    _write_record(_sent_today(), {**_read_more(), "tries": tries, "tries_day": _today()})


def _signed_in_and_sharing() -> bool:
    """Whether this computer holds a Kiln sign-in it can send with, and
    shares (:func:`kiln.bench.sharing`).  Unsure is no."""
    try:
        from kiln.auth_session import resolve_api_bearer
        from kiln.bench import sharing

        return bool(sharing()) and bool(resolve_api_bearer().token)
    except Exception:  # noqa: BLE001
        return False


def _answer(body: dict[str, Any]) -> dict[str, Any] | None:
    """What Kiln's servers answered to *body*, taken or refused, or ``None``
    when they could not be reached.  Never raises."""
    try:
        from kiln.history_courier import _request

        answer = _request("printer_self_report", "POST", PUSH_PATH, body, timeout=_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 -- non-fatal, like the heartbeat
        _logger.debug("printer self report not pushed (non-fatal): %s", exc)
        return None
    if not isinstance(answer, dict) or answer.get("code") in _NO_ANSWER:
        return None
    return answer


def push(body: dict[str, Any]) -> bool:
    """One body to Kiln's API as the signed-in person; whether it was taken.
    Never raises."""
    answer = _answer(body)
    return answer is not None and answer.get("success") is True


def _servers_say_send() -> bool:
    """Whether Kiln's servers say this account's reports may be sent today.

    Asked before any report leaves, once a day, with a request that carries
    no report.  Anything but a plain yes holds every report at least until
    tomorrow, or for as many days as the answer asks, and an answer that says
    to stop ends all asking and sending for good; servers that cannot be
    reached count as one of the day's tries.
    """
    global _asked_in_process  # noqa: PLW0603
    if _asked_in_process == _today():
        return True
    answer = _answer({"format": PUSH_FORMAT, "ask": True})
    if answer is None:
        _count_a_try()
        return False
    if _stop_if_told(answer):
        return False
    if answer.get("success") is True and answer.get("send") is True and "hold_days" not in answer:
        _asked_in_process = _today()
        return True
    _hold(answer.get("hold_days"))
    return False


def _may_send() -> bool:
    """Whether this program may send at all: a person's own install, signed
    in and sharing.  Unsure is no."""
    try:
        from kiln.heartbeat import _is_ephemeral_runner, _is_hosted_multitenant

        return not _is_ephemeral_runner() and not _is_hosted_multitenant() and _signed_in_and_sharing()
    except Exception:  # noqa: BLE001
        return False


def _codes_for(adapter: Any, code: str) -> frozenset[str]:
    """Every one-way code this printer can go by: *code*, the one its report
    was made under, and the one made from how this computer reaches it.  A
    printer is checked and recorded under all of them, so it is the same
    printer to the day's record whichever one a report was made under."""
    codes = {code}
    with contextlib.suppress(Exception):
        from kiln.outbound_guard import machine_code
        from kiln.registry import stable_machine_fingerprint

        reached = machine_code(stable_machine_fingerprint(adapter))
        if reached:
            codes.add(reached)
    return frozenset(codes)


def _completed(adapter: Any) -> bool:
    """Let a printer that can (``complete_status_report``) ask for what it
    has not heard yet, such as its version; whether it was given the chance.
    The report goes whether or not the printer answers."""
    complete = getattr(adapter, "complete_status_report", None)
    if not callable(complete):
        return False
    with contextlib.suppress(Exception):
        complete()
    return True


def send_for(adapter: Any) -> bool:
    """*adapter*'s report, sent now unless it already went out today; whether
    it was taken.  A computer that is signed out, or does not share, sends
    nothing, and neither does one Kiln's servers asked to hold or to stop
    for good.  Whatever
    Kiln's servers answer, taken or refused, ends the day for that printer;
    only servers that cannot be reached are tried again, a few times a day.
    Never raises."""
    try:
        if not _may_send():
            return False
        with _lock:
            if _stopped() or _held() or _tries_today() >= _MAX_TRIES:
                return False
            made = _body_for(adapter)
            if made is None:
                return False
            codes = _codes_for(adapter, made[0])
            if codes & _sent_today():
                return False
            if not _servers_say_send():
                return False
            # Only a report that is about to go asks its printer anything, and
            # under the lock, so two paths arriving together ask once.
            if _completed(adapter):
                # What the printer said when asked can mean it has no report after all.
                made = _body_for(adapter)
                if made is None:
                    return False
                # A printer can be told apart another way once it has been asked (by its
                # serial, where before only its address was known).  Both ways are checked
                # and both recorded, so a program started later the same day sends nothing.
                if made[0] in _sent_today():
                    for code in codes:
                        _mark_sent(code)
                    return False
                codes |= {made[0]}
            answer = _answer(made[1])
            if answer is None:
                _count_a_try()
                return False
            for code in codes:
                _mark_sent(code)
            if not _stop_if_told(answer) and "hold_days" in answer:
                _hold(answer.get("hold_days"))
            return answer.get("success") is True
    except Exception as exc:  # noqa: BLE001 -- non-fatal, like the heartbeat
        _logger.debug("printer self report not sent (non-fatal): %s", exc)
        return False


def send_after_heartbeat() -> int:
    """What the heartbeat calls once it has been sent for the day; how many
    reports were taken."""
    if not _may_send():
        return 0
    taken = 0
    for adapter in _registered():
        if taken >= MAX_PRINTERS:
            break
        taken += send_for(adapter)
    return taken
