"""Bambu Lab adapter for the Kiln printer abstraction layer."""

from __future__ import annotations

import contextlib
import copy
import ftplib
import hashlib
import hmac
import json
import logging
import os
import posixpath
import re
import select
import socket
import ssl
import struct
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, ClassVar

import paho.mqtt.client as mqtt

from kiln import plain_words as _plain_words
from kiln.bambu_trays import EXTERNAL_SPOOL_TRAY as _EXTERNAL_SPOOL_TRAY
from kiln.bambu_trays import KIND_UNKNOWN as _KIND_UNKNOWN
from kiln.bambu_trays import NO_TRAY as _NO_TRAY
from kiln.bambu_trays import TOOL_BOXES as _TOOL_BOXES
from kiln.bambu_trays import ToolBox as _ToolBox
from kiln.bambu_trays import TrayRef as _TrayRef
from kiln.bambu_trays import describe_tray_id as _describe_tray_id
from kiln.bambu_trays import feeding_record as _feeding_record
from kiln.bambu_trays import mapping_pairs as _mapping_pairs
from kiln.bambu_trays import read_extruder_slot as _read_extruder_slot
from kiln.bambu_trays import read_tray_id as _read_tray_id
from kiln.bambu_trays import reading_slots as _reading_slots
from kiln.bambu_trays import slot_name as _slot_name
from kiln.bambu_trays import slot_tray_id as _slot_tray_id
from kiln.bambu_trays import spool_fields as _spool_fields
from kiln.bambu_trays import tool_kind as _tool_kind
from kiln.bambu_trays import tray_name as _bambu_tray_name
from kiln.bambu_trays import unit_kind as _unit_kind
from kiln.bambu_trays import unit_label as _unit_label
from kiln.bambu_trays import unit_name as _bambu_unit_name
from kiln.cli_command import kiln_command
from kiln.plain_words import listed as _listed
from kiln.print_start_verdict import CODE_START_NOT_CONFIRMED
from kiln.printer_backends import (
    as_typed,
    need_where,
    refused_credential_advice,
    takes_commands_only_with_both_switches,
)
from kiln.printer_intelligence import chamber_sensor_for_model
from kiln.printers import bambu_own_video
from kiln.printers.bambu_hms_text import (
    ask_in_flight,
    device_type_from_serial,
    lookup_screen_text,
    wait_for_ask,
)
from kiln.printers.bambu_nozzle_plan import SIDE_NAMES as _SIDE_NAMES
from kiln.printers.bambu_nozzle_plan import side_fed as _side_fed
from kiln.printers.bambu_pauses import (
    health_unread,
    names_a_cancel,
    notice_said,
    only_a_cancel,
    pause_named_by,
    stopped_by_a_fault,
)
from kiln.printers.bambu_tool_slots import (
    NOZZLE_LEFT,
    SLOTS_DIFFER_CODE,
    SLOTS_LEFT,
    SlotsAsked,
    tool_fault,
    tool_fault_reading,
)
from kiln.printers.base import (
    BUSY_STATES,
    CAMERA_PROGRAM_REFUSED,
    CANCELED_AND_UNREAD_NOTE,
    CAUSE_CONNECTION_LIMIT,
    CAUSE_SILENT,
    CAUSE_WRONG_ACCESS_CODE,
    CODE_DID_NOT_ANSWER,
    CODE_REFUSED_ACCESS,
    DEFAULT_PURGE_LENGTH_MM,
    FILAMENT_FEED_RATE_MM_MIN,
    FILAMENT_LOADING,
    FILAMENT_UNLOADING,
    NOT_A_PICTURE,
    SLOTS_NOTICE,
    STALE_STATE_WARN_AGE,
    STREAM_FIRST_FRAME_WAIT,
    CameraHandshake,
    CameraStreamError,
    CodedPrintResult,
    FetchCapReached,
    FilamentActivity,
    FilamentHandlingUnsupported,
    FilamentOpPlan,
    FilamentOpResult,
    FolderEntry,
    HomeResult,
    HomingUnsupported,
    JobProgress,
    JobResult,
    NozzleClumpingDetection,
    NozzleSetting,
    PrinterAdapter,
    PrinterCapabilities,
    PrinterError,
    PrinterFile,
    PrinterInfo,
    PrinterState,
    PrinterStatus,
    PrintResult,
    ReconnectBackoff,
    StreamCapability,
    TelemetryCadence,
    UploadResult,
    _record_print_duration,
    _record_progress_at_end,
    because_of,
    capture_rtsp_frame,
    describe_fault_remedy,
    describe_pause,
    describe_unacknowledged_fault,
    format_error_code,
    is_plate_path,
    is_resume_mode_3mf,
    never_sent,
    nothing_sent_yet,
    outcome_printer_name,
    outcome_printer_names,
    over_cap,
    where_parts,
)
from kiln.printers.command_verdict import CommandVerdict
from kiln.printers.progress_motion import forget_job_start, job_elapsed_seconds
from kiln.printers.read_back import READ_BACK_CAP_BYTES as _READ_BACK_CAP
from kiln.quoted_text import fence
from kiln.snapshot_analysis import picture_format
from kiln.spool_said import from_bambu_tray
from kiln.untrusted_zip import UntrustedZipFile

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_MQTT_PORT = 8883
_FTPS_PORT = 990
_MQTT_USERNAME = "bblp"
_FTPS_USERNAME = "bblp"
_TLS_MODE_PIN = "pin"
_TLS_MODE_CA = "ca"
_TLS_MODE_INSECURE = "insecure"
_VALID_TLS_MODES = {_TLS_MODE_PIN, _TLS_MODE_CA, _TLS_MODE_INSECURE}
_DEFAULT_TLS_MODE = _TLS_MODE_PIN
_DEFAULT_BAMBU_PIN_FILE = os.path.join(str(Path.home()), ".kiln", "bambu_tls_pins.json")
_TLS_PIN_FILE_ENV = "KILN_BAMBU_TLS_PIN_FILE"
_TLS_MODE_ENV = "KILN_BAMBU_TLS_MODE"
_TLS_FINGERPRINT_ENV = "KILN_BAMBU_TLS_FINGERPRINT"

_CONNACK_CREDENTIAL_REFUSALS: frozenset[int] = frozenset({4, 5, 134, 135})


def _connack_code(reason_code: Any) -> int:
    """The number in a CONNACK answer, whichever paho callback style sent it."""
    if reason_code is None:
        return 0
    value = getattr(reason_code, "value", None)
    if isinstance(value, int):
        return value
    try:
        return int(reason_code)
    except (TypeError, ValueError):
        return 0


_SINGLE_CLIENT_MSG = (
    "MQTT connection rejected — something else is already connected. "
    "Bambu printers allow only a few LAN clients at once."
)
_SINGLE_CLIENT_FTPS_MSG = (
    "FTPS TLS handshake failed — something else may be holding the "
    "connection. Bambu printers allow only a few LAN clients at once."
)

_DEFAULT_IDLE_DISCONNECT_S: float = 120.0
_IDLE_DISCONNECT_ENV = "KILN_BAMBU_IDLE_DISCONNECT_S"

_STALE_STATE_MAX_AGE: float = STALE_STATE_WARN_AGE
_FTPS_MAX_RETRIES: int = 3


# Mapping from Bambu ``gcode_state`` strings to :class:`PrinterStatus`
_STATE_MAP: dict[str, PrinterStatus] = {
    "idle": PrinterStatus.IDLE,
    "finish": PrinterStatus.IDLE,
    "running": PrinterStatus.PRINTING,
    "prepare": PrinterStatus.BUSY,
    "slicing": PrinterStatus.BUSY,
    "init": PrinterStatus.BUSY,
    "pause": PrinterStatus.PAUSED,
    "failed": PrinterStatus.ERROR,
    "cancelling": PrinterStatus.CANCELLING,
    "offline": PrinterStatus.OFFLINE,
    "unknown": PrinterStatus.UNKNOWN,
}

# How the last job ENDED, for the ``gcode_state`` values that say so
_JOB_RESULT_MAP: dict[str, JobResult] = {
    "finish": JobResult.COMPLETED,
}

# States that indicate a print job is active or starting.
_PRINT_ACTIVE_STATES: frozenset[str] = frozenset(
    {
        "running",
        "prepare",
        "slicing",
        "init",
    }
)

_SPEED_PROFILES: dict[str, int] = {
    "silent": 1,
    "standard": 2,
    "sport": 3,
    "ludicrous": 4,
}
_SPEED_PROFILE_NAMES: dict[int, str] = {v: k for k, v in _SPEED_PROFILES.items()}


#: The codes a printer's command check answers with.
_COMMAND_CHECK_CODES: frozenset[int] = frozenset(range(0x05024007, 0x0502400D))
#: The code of anything the printer's command check turned down.
CODE_DEVELOPER_MODE_NEEDED = "DEVELOPER_MODE_NEEDED"
#: The code of a file the printer's closed file port kept Kiln from sending.
CODE_FILE_PORT_SHUT = "PRINTER_FILE_PORT_SHUT"

_KNOWN_PRINT_ERRORS: dict[int, str] = {
    84033543: takes_commands_only_with_both_switches(),
}

#: What a person does about a printer that takes the sign-in and sends no
#: status.
_NO_STATUS_YET = (
    "The printer took Kiln's sign-in and has sent no status yet, so Kiln cannot tell what it is doing. "
    "If that does not change, check the serial number saved for it in Kiln: it is "
    f"{need_where('bambu', 'serial')}. Look at the printer's screen before doing anything."
)

_NOZZLE_CLUMP_ERROR_PREFIXES: tuple[str, ...] = (
    "03008014",   # Nozzle clumping detection by probing (A1 series)
)

_NOZZLE_CLUMP_SCHEDULE = (
    "first probe after the first object's walls on layer 3, then once per "
    "~8 g of filament consumed"
)

_NOZZLE_CLUMP_MESSAGE = (
    "Nozzle clumping detection paused the print (screen code 0300-8014). "
    "On the A1 / A1 mini the printer taps the nozzle just off the bed to feel "
    "for a melted blob (" + _NOZZLE_CLUMP_SCHEDULE + ").  It can mean plastic "
    "built up around the nozzle or a build plate that is not seated, and the "
    "check is not always right: it also goes off when the nozzle only touched "
    "the plate or something on it.  FIX: clear any plastic off the nozzle tip, seat the "
    "build plate, and start the print again, or "
    "retry with nozzle_clog_detect=False to skip the probe.  "
    "CLI: " + kiln_command("print <file> --no-nozzle-check") + ".  "
    "MCP: start_print(file, nozzle_clog_detect=False)."
)


_HOMED_AXIS_BITS: dict[str, int] = {"x": 0, "y": 1, "z": 2}
HOMED_AXES_FIELD = "print.home_flag[bits 0-2]"

_CLUMP_HOME_FLAG_ON_BIT = 24
_CLUMP_HOME_FLAG_SUPPORTED_BIT = 25
_CLUMP_CFG_ON_BIT = 24
_CLUMP_FUN_SUPPORTED_BIT = 13
_CLUMP_FUN2_THREE_WAY_BIT = 15
_CLUMP_CFG_THREE_WAY_SHIFT = 43
_CLUMP_THREE_WAY_MODES: dict[int, str] = {0: "off", 1: "on", 2: "auto"}
#: What ``nozzle_blob_detect_v2`` takes for each three-way mode.
_CLUMP_THREE_WAY_VALUES: dict[str, int] = {"off": 0, "on": 1, "auto": 2}
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")

CLUMP_SOURCE_HOME_FLAG = "bambu_mqtt_home_flag"
CLUMP_SOURCE_CFG = "bambu_mqtt_cfg"
CLUMP_SOURCE_THREE_WAY = "bambu_mqtt_cfg_smart"


def _hex_flag(raw: Any) -> int | None:
    """A hex flag field of the report as an integer, or ``None`` when absent or holding no hex digits."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if text[:2].lower() == "0x":
        text = text[2:]
    digits = "".join(c for c in text if c in _HEX_DIGITS)
    return int(digits, 16) if digits else None


def prints_from_internal_storage(status: dict[str, Any]) -> bool | None:
    """The printer's own word on whether it prints from internal storage with no stick (``fun2`` bit 0), or ``None`` when its report does not say."""
    fun2 = _hex_flag(status.get("fun2"))
    return None if fun2 is None else bool(fun2 & 1)


def storage_stick_state(status: dict[str, Any]) -> int | None:
    """The printer's report of its storage stick or card: 0 none, 1 inserted and working, 2 faulty, 3 read-only.

    Read from ``aux`` bits 12-13 when the report carries ``aux``, else from
    ``home_flag`` bits 8-9, else from the ``sdcard`` yes or no; ``None`` when
    the report says nothing about it.
    """
    aux = _hex_flag(status.get("aux"))
    if aux is not None:
        return (aux >> 12) & 0b11
    home = status.get("home_flag")
    if isinstance(home, int) and not isinstance(home, bool):
        return (home >> 8) & 0b11
    card = status.get("sdcard")
    if isinstance(card, bool):
        return _STICK_READY if card else _STICK_NONE
    return None


def decode_nozzle_clumping_switch(status: dict[str, Any]) -> tuple[str, bool, str | None] | None:
    """``(source, supported, mode)`` from a ``print`` report, or ``None`` when the report states nothing about the setting."""
    cfg = _hex_flag(status.get("cfg"))
    fun = _hex_flag(status.get("fun"))
    fun2 = _hex_flag(status.get("fun2"))
    raw_home = status.get("home_flag")
    home_flag = raw_home if isinstance(raw_home, int) and not isinstance(raw_home, bool) else None

    def on_off(flags: int, bit: int) -> str:
        return "on" if (flags >> bit) & 1 else "off"

    if fun2 is not None and (fun2 >> _CLUMP_FUN2_THREE_WAY_BIT) & 1:
        mode = None if cfg is None else _CLUMP_THREE_WAY_MODES.get((cfg >> _CLUMP_CFG_THREE_WAY_SHIFT) & 0b11)
        return CLUMP_SOURCE_THREE_WAY, True, mode
    if fun is not None:
        if not (fun >> _CLUMP_FUN_SUPPORTED_BIT) & 1:
            return CLUMP_SOURCE_CFG, False, None
        if cfg is not None:
            return CLUMP_SOURCE_CFG, True, on_off(cfg, _CLUMP_CFG_ON_BIT)
        if home_flag is not None:
            return CLUMP_SOURCE_HOME_FLAG, True, on_off(home_flag, _CLUMP_HOME_FLAG_ON_BIT)
        return CLUMP_SOURCE_CFG, True, None
    if home_flag is not None:
        if not (home_flag >> _CLUMP_HOME_FLAG_SUPPORTED_BIT) & 1:
            return CLUMP_SOURCE_HOME_FLAG, False, None
        return CLUMP_SOURCE_HOME_FLAG, True, on_off(home_flag, _CLUMP_HOME_FLAG_ON_BIT)
    return None


def _is_nozzle_clump_error(error_code: int) -> bool:
    """Check if an error code matches a known nozzle clumping HMS code."""
    hex_code = f"{error_code:08X}"
    return any(hex_code.startswith(prefix) for prefix in _NOZZLE_CLUMP_ERROR_PREFIXES)


# Screen codes that mean the extruder is not moving filament as it should.
_FLOW_ANOMALY_ERROR_PREFIXES: tuple[str, ...] = ()

# Severity mapping for flow-anomaly codes
_FLOW_ANOMALY_SEVERITY: dict[str, str] = {}

# Of the flow-anomaly codes, the ones that mean the filament is jammed
_FLOW_ANOMALY_JAM_PREFIXES: frozenset[str] = frozenset()


def _classify_flow_anomaly(error_code: int) -> tuple[str, str] | None:
    """Return (event_type, severity) for a flow-anomaly HMS code."""
    if not error_code:
        return None
    hex_code = f"{error_code:08X}"
    for prefix in _FLOW_ANOMALY_ERROR_PREFIXES:
        if hex_code.startswith(prefix):
            event_type = (
                "filament_jam" if prefix in _FLOW_ANOMALY_JAM_PREFIXES
                else "under_extrusion"
            )
            severity = _FLOW_ANOMALY_SEVERITY.get(prefix, "medium")
            return event_type, severity
    return None

_BAMBU_HMS_WIKI_URL = (
    "https://wiki.bambulab.com/en/{model}/troubleshooting/hmscode/{code}"
)
_BAMBU_HMS_INDEX_URL = "https://wiki.bambulab.com/en/hms/home"


_AMS_UNIT_FAMILIES: tuple[str, ...] = ("0700", "1200", "1800")
_AMS_SLOT_FAMILIES: dict[str, str] = {"7": "7000", "2": "2000"}


def _hms_group(hex_digits: str) -> str:
    """``"12008007"`` -> ``"1200_8007"`` (4-hex groups, the screen's form)."""
    h = hex_digits.upper()
    return "_".join(h[i : i + 4] for i in range(0, len(h), 4))


def normalize_bambu_hms(code: str) -> tuple[str, int | None, int | None]:
    """``(canonical 16-hex code, ams_unit_index, slot_index)``."""
    hex_only = "".join(c for c in str(code).upper() if c in "0123456789ABCDEF")
    if len(hex_only) < 8:
        return "", None, None
    hex_only = hex_only[:16].ljust(16, "0")
    g = [hex_only[i : i + 4] for i in range(0, 16, 4)]
    unit: int | None = None
    slot: int | None = None
    base = g[0][:3] + "0"
    if base in _AMS_UNIT_FAMILIES and g[0][3] in "0123":
        unit = int(g[0][3])
        g[0] = base
    slot_base = _AMS_SLOT_FAMILIES.get(g[1][0])
    if slot_base and g[1][1] in "0123" and g[1][2:] == "00":
        slot = int(g[1][1])
        g[1] = slot_base
    return "_".join(g), unit, slot


_BAMBU_HMS_FILAMENT_FAULTS: dict[str, tuple[str, str]] = {
    "0700_7000_0002_0001": (
        "Failed to pull the filament out of the extruder. The extruder may be clogged, or the filament broken inside it.",
        "x1",
    ),
    "0700_7000_0002_0002": (
        "Failed to feed the filament into the toolhead. The filament or the spool may be stuck.",
        "x1",
    ),
    "0700_7000_0002_0003": (
        "Failed to extrude the filament. The extruder or nozzle may be clogged.",
        "x1",
    ),
    "0700_7000_0002_0004": (
        "Failed to pull the filament back from the toolhead to the AMS. The filament or the spool may be stuck.",
        "x1",
    ),
    "0700_7000_0002_0005": (
        "Failed to feed the filament outside the AMS. Clip the end of the filament flat and check whether the spool is stuck.",
        "x1",
    ),
    "0700_7000_0002_0006": (
        "Timed out purging the old filament. The filament may be stuck, or the extruder / nozzle clogged.",
        "x1",
    ),
    "0700_7000_0002_0007": (
        "The AMS filament ran out. Load new filament into the same slot and resume.",
        "x1",
    ),
    "0700_2000_0002_0003": (
        "The filament may be broken inside the AMS.",
        "x1",
    ),
    "0700_2000_0002_0004": (
        "The filament may be broken in the toolhead.",
        "x1",
    ),
    "0700_2000_0002_0005": (
        "The filament ran out and purging the old filament went abnormally. Check whether filament is stuck in the toolhead.",
        "x1",
    ),
    "0700_2000_0002_0009": (
        "Failed to extrude the filament. The extruder may be clogged, or the filament too thin, letting the extruder slip.",
        "p2s",
    ),
    "1200_2000_0002_0003": (
        "The AMS lite filament may be broken in the PTFE tube.",
        "a1-mini",
    ),
    "1200_2000_0002_0004": (
        "The AMS lite filament may be broken in the toolhead.",
        "a1",
    ),
    "1200_2000_0002_0005": (
        "The AMS lite filament ran out and purging the old filament went abnormally. Check whether filament is stuck in the toolhead.",
        "a2l",
    ),
    "1200_2000_0002_0006": (
        "Failed to extrude the AMS lite filament. The extruder may be clogged, or the filament too thin, letting the extruder slip.",
        "a1-mini",
    ),
    "1200_2000_0002_0009": (
        "Failed to extrude the AMS lite filament. The extruder may be clogged, or the filament too thin, letting the extruder slip.",
        "a2l",
    ),
    "1200_8000_0002_0001": (
        "The AMS lite filament may be tangled or stuck.",
        "a1-mini",
    ),
    "0300_0900_0002_0001": (
        "The extrusion motor is overloaded. The extruder may be clogged, or filament stuck in the toolhead.",
        "p2s",
    ),
    "0300_0900_0002_0002": (
        "The extrusion resistance is abnormal. The extruder may be clogged, or filament stuck in the toolhead.",
        "p2s",
    ),
    "0300_0900_0002_0003": (
        "The extruder is extruding abnormally. It may be clogged, or the filament too thin, letting the extruder slip.",
        "p2s",
    ),
    "0300_1A00_0002_0001": (
        "The nozzle is covered with filament, or the build plate is crooked.",
        "a1-mini",
    ),
    "0300_1A00_0002_0002": (
        "The extrusion force sensor detects that the nozzle is clogged.",
        "a1-mini",
    ),
}

#: What the health codes that share these first eight digits are about.
_BAMBU_HMS_FAMILIES: dict[str, str] = {
    "0700_7000": "loading and unloading AMS filament",
    "0700_2000": "an AMS slot and its filament",
    "1200_2000": "an AMS lite slot and its filament",
    "1200_8000": "the AMS lite feeding filament",
    "0300_0900": "the extruder pushing filament",
    "0300_1A00": "the nozzle and the sensors around it",
}

# print_error readings

#: What a code's line ends with for a person who holds no Kiln sign-in.
_SIGN_IN_OFFER = (
    "; Kiln's reading of this code -- what to check and what fixes it -- is free with a Kiln sign-in"
)
#: Where the reading is, for a code whose public line is only its kind.
_PRIVATE_READING_POINTER = f"Check the printer's own screen for its message{_SIGN_IN_OFFER}"

_BAMBU_PRINT_ERROR_FAULTS: dict[str, str] = {
    "12008001": (
        f"This is an AMS lite filament-cut fault. {_PRIVATE_READING_POINTER}"
    ),
    "12008007": (
        f"This is an AMS lite filament feed fault. {_PRIVATE_READING_POINTER}"
    ),
    "12008010": (
        f"This is an AMS lite filament feed fault. {_PRIVATE_READING_POINTER}"
    ),
    "03004000": (
        f"This is a Z-axis homing fault. {_PRIVATE_READING_POINTER}"
    ),
    "12008003": "The AMS could not pull the filament back out of the extruder",
    "12008014": "The AMS could not find where the filament is in the path",
    "12008016": "The extruder is not extruding normally",
    "03008003": (
        "The printer's camera saw what looks like a failed print (loose "
        "strands where the part should be) and paused the job; look at the "
        "part before you resume"
    ),
    "03008005": "The cover on the front of the toolhead came off and the printer paused",
    "0300404B": "The printer stopped the job because the front door or top cover was open",
    "0300400C": "The print was canceled",
    # The nozzle-clumping family of fault codes
    "03008014": (
        "The printer's nozzle check thinks plastic has built up around the "
        "nozzle, or that the build plate is not seated, and paused; the check "
        "is not always right, and it also goes off when the nozzle only "
        "touched the plate or something on it"
    ),
    "0500C010": (
        "The printer's microSD card failed a read or write, so the file "
        "could not be stored and the print did not start. Reinsert the card, "
        "or replace it if this repeats; nothing heated"
    ),
}

# Prefixes that name a module in BOTH namespaces
_HMS_NAMESPACE_COLLISIONS: dict[str, str] = {
    "03004000": (
        "HMS 0300-4000 is serial-port / G-code data transmission between "
        "the toolhead and the mainboard -- unrelated to homing"
    ),
}

#: What the codes that share these first four digits are about, as a group.
#: A group never says what one code in it means.
_BAMBU_PRINT_ERROR_GROUPS: dict[str, str] = {
    "0300": "moving, heating, doors and covers, and pauses",
    "0500": "files, storage, the network, cameras, build plates and what is attached to the printer",
    "0700": "the AMS, the filament it feeds, and changing filament or hotends",
    "1200": "the AMS lite and the filament it feeds",
}


def _group_line(subject: str) -> str:
    """What is said for a code Kiln knows only by its group."""
    return (
        f"Kiln has no reading for this code. Codes that start the same way cover {subject}, so the "
        "number alone doesn't say what happened; the printer's screen shows Bambu's own sentence for it."
    )


@dataclass(frozen=True)
class BambuFaultReading:
    """One fault code, read once, for every door that shows it."""

    reading: str
    remedy: str | None = None
    url: str | None = None
    decoded: dict[str, Any] | None = None
    safety_alert: dict[str, Any] | None = None
    note: str | None = None

    @property
    def private(self) -> bool:
        """Did kiln-pro supply this reading?"""
        return self.decoded is not None


def _known_only_by_group(code: str, kind: str) -> bool:
    """Is Kiln's own line for *code* no more than what kind of code it is?"""
    if kind == "print_error":
        digits = "".join(c for c in str(code).upper() if c in _HEX_DIGITS)
        line = _BAMBU_PRINT_ERROR_FAULTS.get(digits[:8])
        return line is None or _PRIVATE_READING_POINTER in line
    return normalize_bambu_hms(code)[0] not in _BAMBU_HMS_FILAMENT_FAULTS


def read_bambu_fault(
    code: str, *, kind: str = "hms", wait: bool = True, device_type: str = ""
) -> BambuFaultReading:
    """Read a Bambu fault code, once, for every door that shows it.

    First Kiln's reading of the exact code, then the sentence the printer's
    own screen shows for it on *device_type*, and only then the code's group,
    said as a group.  A code that names a pause is read as that pause.
    """
    from kiln import _pro_fault_bridge

    own = lookup_screen_text(code, device_type=device_type, kind=kind) if device_type else None
    pause = pause_named_by(code)
    if pause is not None:
        return BambuFaultReading(reading=own[0] if own else pause.happened, remedy=pause.fix)
    decoded = _pro_fault_bridge.decode_fault(code, kind=kind, wait=wait)
    alert = _pro_fault_bridge.safety_alert(code, kind=kind, wait=wait)
    public_reading, url = describe_bambu_filament_fault_public(code, kind=kind)
    if own is not None and _known_only_by_group(code, kind):
        public_reading = own[0]
    if decoded is None:
        return BambuFaultReading(
            reading=public_reading, url=url, safety_alert=alert,
            note=_pro_fault_bridge.note_for(code, kind=kind),
        )
    reading = str(decoded["cause"]).strip()
    fix = decoded.get("fix")
    remedy = fix.strip() if isinstance(fix, str) and fix.strip() else None
    return BambuFaultReading(reading=reading, remedy=remedy, url=url, decoded=decoded, safety_alert=alert)


#: What a person is told of a start the printer has not yet confirmed.
START_NOT_CONFIRMED = (
    "Kiln sent the print to the printer, and the printer has not said it started. Look at the printer's screen. "
    "If nothing is starting there, ask to print it again."
)
#: What a person is told to do when the printer turned a start down.
_START_TURNED_DOWN_NEXT = "Look at the printer's screen, clear the message there, then start the print again."


def _start_failure_sentence(error_code: int | None, *, device_type: str = "") -> str:
    """What a person is told when the printer, told to start a print,
    reported a failure instead: that the print was sent and not started,
    the printer's error as its screen shows it with Kiln's reading of it,
    and what to do next.  Never raises."""
    lead = "Kiln sent the print to the printer, and the printer didn't start it"
    if error_code is None:
        return f"{lead}. {_START_TURNED_DOWN_NEXT}"
    shown = format_error_code(error_code) or str(error_code)
    known = _KNOWN_PRINT_ERRORS.get(error_code)
    if known:
        return f"{lead}. {known}" if shown in known else f"{lead}: it reported error {shown}. {known}"
    if _is_nozzle_clump_error(error_code):
        return f"{lead}. {_NOZZLE_CLUMP_MESSAGE}"
    try:
        fault = read_bambu_fault(shown, kind="print_error", wait=False, device_type=device_type)
        reading = fault.reading.strip()
        remedy = (fault.remedy or "").strip()
    except Exception:  # noqa: BLE001 -- the code alone is still said
        logger.debug("start failure reading unavailable", exc_info=True)
        reading, remedy = "", ""
    said = f"{lead}: it reported error {shown}."
    if reading:
        said += f" {reading if reading.endswith('.') else reading + '.'}"
    if remedy:
        said += f" {remedy if remedy.endswith('.') else remedy + '.'}"
    return f"{said} {_START_TURNED_DOWN_NEXT}"


def describe_bambu_filament_fault(
    code: str, *, kind: str = "hms"
) -> tuple[str, str | None]:
    """``(plain-language reading, wiki URL or None)`` for a Bambu fault."""
    fault = read_bambu_fault(code, kind=kind)
    return fault.reading, fault.url


def describe_bambu_filament_fault_public(
    code: str, *, kind: str = "hms"
) -> tuple[str, str | None]:
    """``(reading, wiki URL or None)`` from public Kiln's own tables only."""
    pause = pause_named_by(code)
    if pause is not None:
        return pause.happened, None
    if kind == "print_error":
        hex_only = "".join(c for c in str(code).upper() if c in "0123456789ABCDEF")
        prefix = hex_only[:8]
        reading = _BAMBU_PRINT_ERROR_FAULTS.get(prefix)
        if reading:
            if reading.endswith(_SIGN_IN_OFFER):
                from kiln.auth_session import holds_a_sign_in

                if holds_a_sign_in():
                    reading = reading.removesuffix(_SIGN_IN_OFFER)
            return f"{reading}.", None
        if about_a_tool := tool_fault_reading(prefix):
            return about_a_tool, None
        subject = _BAMBU_PRINT_ERROR_GROUPS.get(prefix[:4])
        if subject:
            return _group_line(subject), None
        return (
            "Kiln has no reading for this code; the printer's screen shows "
            "Bambu's own sentence for it.",
            None,
        )

    canonical, unit, slot = normalize_bambu_hms(code)
    if not canonical:
        return f"The printer reported {code}, which is not a readable HMS code.", None
    where = ""
    if unit is not None and slot is not None:
        with contextlib.suppress(ValueError):
            where = f" (slot {_bambu_tray_name(unit, slot)})"
    elif unit is not None:
        with contextlib.suppress(ValueError):
            where = f" (AMS {_bambu_unit_name(unit)})"
    entry = _BAMBU_HMS_FILAMENT_FAULTS.get(canonical)
    if entry is not None:
        reading, model = entry
        return f"{reading}{where}", _BAMBU_HMS_WIKI_URL.format(
            model=model, code=canonical
        )
    shown = _hms_group(canonical.replace("_", ""))
    family = _BAMBU_HMS_FAMILIES.get(canonical[:9])
    if family:
        return (
            f"The printer reported {shown}{where}. Kiln has no reading for this "
            f"exact code; codes that start the same way are about {family}.",
            _BAMBU_HMS_INDEX_URL,
        )
    return (
        f"The printer reported {shown}{where}, a fault Kiln has no reading for.",
        _BAMBU_HMS_INDEX_URL,
    )


def format_bambu_hms_code(attr: int, code: int) -> str:
    """An ``hms`` array entry in the four-group form the vendor files it under."""
    return _hms_group(f"{attr:08X}{code:08X}").replace("_", "-")


def compose_bambu_faults(
    status: dict[str, Any], *, device_type: str = ""
) -> list[dict[str, Any]]:
    """Every fault *status* carries, each as its own screen would show it."""
    faults: list[dict[str, Any]] = []
    seen: set[str] = set()

    raw_error = status.get("print_error")
    error_int: int | None = None
    if raw_error is not None:
        with contextlib.suppress(TypeError, ValueError):
            error_int = int(raw_error)
    pretty = format_error_code(error_int)
    if pretty is not None and error_int is not None:
        entry: dict[str, Any] = {
            "code": pretty,
            "kind": "print_error",
            "raw": {"print_error": error_int},
        }
        found = lookup_screen_text(pretty, device_type=device_type, kind="print_error")
        if found is not None:
            entry["screen_text"], entry["source"] = found
        _attach_reading(entry, device_type=device_type)
        faults.append(entry)
        seen.add(pretty)

    hms = status.get("hms")
    if isinstance(hms, list):
        for item in hms:
            if not isinstance(item, dict):
                continue
            try:
                attr = int(item.get("attr") or 0)
                code = int(item.get("code") or 0)
            except (TypeError, ValueError):
                continue
            if attr < 0 or code < 0 or not (attr or code):
                continue
            shown = format_bambu_hms_code(attr, code)
            if shown in seen:
                continue
            seen.add(shown)
            entry = {
                "code": shown,
                "kind": "hms",
                "raw": {"attr": attr, "code": code},
            }
            found = lookup_screen_text(shown, device_type=device_type, kind="hms")
            if found is not None:
                entry["screen_text"], entry["source"] = found
            _attach_reading(entry, device_type=device_type)
            faults.append(entry)
    return faults


def _kiln_has_words_for(code: str, kind: str) -> bool:
    """Whether Kiln has its own words for this one code: its reading of it,
    a line for it in public Kiln's own table, or a safety warning.  A line
    for the code's whole family, or none at all, is not words for the code."""
    fault = read_bambu_fault(code, kind=kind)
    if fault.decoded is not None or fault.safety_alert:
        return True
    if kind == "print_error":
        hex_only = "".join(c for c in str(code).upper() if c in "0123456789ABCDEF")
        return hex_only[:8] in _BAMBU_PRINT_ERROR_FAULTS
    canonical, _unit, _slot = normalize_bambu_hms(code)
    return bool(canonical) and canonical in _BAMBU_HMS_FILAMENT_FAULTS


def _await_screen_text(faults: list[dict[str, Any]], *, device_type: str) -> None:
    """Wait for a running ask, then add the screen's words to entries that lack them.

    Only a notice that would otherwise carry no words for its code waits:
    one whose codes Kiln has its own words for goes at once, and the next
    status read carries the screen's words once they arrive."""
    missing = [entry for entry in faults if "screen_text" not in entry]
    if not missing or not device_type:
        return
    if all(_kiln_has_words_for(entry["code"], entry["kind"]) for entry in missing):
        return
    wait_for_ask(device_type)
    for entry in missing:
        found = lookup_screen_text(entry["code"], device_type=device_type, kind=entry["kind"])
        if found is not None:
            entry["screen_text"], entry["source"] = found


def _note_standing_faults(printer: str, faults: list[dict[str, Any]] | None) -> None:
    """Tell the fault reader which codes stand on *printer* now, so a code
    that stands is asked about once and a code that clears is asked about
    again when it comes back."""
    from kiln import _pro_fault_bridge

    try:
        _pro_fault_bridge.standing(
            printer, [(entry["code"], entry["kind"]) for entry in faults or ()]
        )
    except Exception:  # noqa: BLE001 -- bookkeeping never costs a status read
        logger.debug("standing fault codes not recorded", exc_info=True)


def _attach_reading(entry: dict[str, Any], *, device_type: str = "") -> None:
    """Put Kiln's reading of *entry*'s code on the entry, in the entry's own namespace."""
    fault = read_bambu_fault(entry["code"], kind=entry["kind"], device_type=device_type)
    entry["reading"] = fault.reading
    if fault.remedy:
        entry["remedy"] = fault.remedy
    if fault.safety_alert:
        entry["safety"] = fault.safety_alert["means"]


# Bambu LED node names.
_VALID_LED_NODES: frozenset[str] = frozenset({"chamber_light", "work_light"})
_VALID_LED_MODES: frozenset[str] = frozenset({"on", "off", "flashing"})

_FAN_NODE_TO_INDEX: dict[str, int] = {
    "part": 1,
    "part_cooling": 1,
    "cooling": 1,
    "aux": 2,
    "auxiliary": 2,
    "chamber": 3,
}

_FAN_INDEX_TO_FIELD: dict[int, str] = {
    1: "cooling_fan_speed",
    2: "big_fan1_speed",
    3: "big_fan2_speed",
}

_COMMAND_CONFIRM_WINDOW_S: float = 3.0

_FAN_CONFIRM_WINDOW_S: float = 10.0

#: How long after the printer answers a command its status report is given to show the change.
_ANSWER_SETTLE_S: float = 6.0
#: How many command answers are kept, newest last.
_ANSWERS_KEPT = 32
#: The sections of a message a command and its answer travel in.
_COMMAND_SECTIONS: tuple[str, ...] = ("print", "system")
#: The longest a command waits to hear that the printer's command check turned it down.
_COMMAND_CHECK_WAIT_S: float = 1.5
#: Commands whose reply says the printer did them, so their answer is always waited for.
_ALWAYS_HEARD: frozenset[str] = frozenset({"pause", "resume", "stop"})
#: The commands that start a print; their answer is read where the start is watched.
_START_COMMANDS: tuple[str, ...] = ("project_file", "gcode_file")


@dataclass(frozen=True)
class _SendStamp:
    """When a command went out, and what its field said just before it."""

    at: float
    prior: Any = None
    prior_seen: float = 0.0

_BAMBU_FTP_URL_MODELS: frozenset[str] = frozenset({"bambu_p2s", "p2s"})

# The directory that form points into
_BAMBU_FTP_URL_DIR = "cache"

#: The storage path naming the file server's own top folder, used when it holds no named job folder.
_ROOT_STORAGE = ""

#: Families that keep jobs in the SD-card layout; on these a missing folder never makes the top folder storage.
_SD_CARD_FAMILIES: frozenset[str] = frozenset({"a1", "a1_mini", "a2l", "p1p", "p1s", "x1c", "x1e"})

#: Open-frame families: no chamber, so no chamber fan; the adapter drops that field for them.
_NO_CHAMBER_FAN_FAMILIES: frozenset[str] = frozenset({"a1", "a1_mini", "a2l", "p1p"})

#: The storage marker for a job Kiln put into the printer's internal storage through its file port.
_INTERNAL_STORAGE = "internal"

#: Families that print from internal storage with no storage stick, for a printer that has not said so itself.
_INTERNAL_STORAGE_FAMILIES: frozenset[str] = frozenset({"h2c", "h2d", "h2d_pro", "h2s", "h3c", "p2s", "p3c", "x2d"})

#: The storage-stick states a printer reports: none inserted, inserted and working (then faulty, read-only).
_STICK_NONE, _STICK_READY = 0, 1

#: How many jobs these printers keep in internal storage before the oldest is dropped.
_INTERNAL_JOBS_KEPT = 8

#: Said with every job sent into internal storage, until one has printed on a real printer.
_INTERNAL_STORAGE_UNTRIED = (
    "Sending a job into a printer's internal storage is new in Kiln and has not been tried on a real "
    "printer yet, so if this goes wrong the fault may be Kiln's own. Tell us what happened: "
)

_ONLY_KILNS_JOBS = (
    "This printer keeps its files in its own internal storage, and Kiln can list only the jobs "
    "Kiln sent there. The printer's own screen shows the rest."
)

#: The highest temperature taken from a report, in degrees C.
_REPORTED_TEMP_CEILING_C = 500

_TOOL_NOT_NAMED = (
    "The printer's report does not say which nozzle is in use, so this is its overall nozzle figure."
)

_TOOL_NOT_GIVEN = (
    "The printer's report gives no usable temperature for the nozzle in use, so this is its overall "
    "nozzle figure."
)

_CHAMBER_UNCHECKED = (
    "The printer sends this chamber temperature itself. Kiln could not look up whether this model "
    "has a chamber sensor."
)

_BAMBU_MODEL_FAMILIES: dict[str, str] = {
    "BBL-A1M": "a1_mini",
    "BBL-A1": "a1",
    "BL-A001": "a1",
    "BL-P001": "x1c",
    "BL-P002": "x1c",
    "BBL-X1C": "x1c",
    "BBL-X1E": "x1e",
    "BBL-P1S": "p1s",
    "BBL-P1P": "p1p",
    "C11": "p1p",
    "C12": "p1s",
    "C13": "x1e",
    "N1": "a1_mini",
    "N2S": "a1",
    "N6": "x2d",
    "N9": "a2l",
    "N7": "p2s",
    "N10": "h3c",
    "N11": "p3c",
    "O1C2": "h2c",
    "O1D": "h2d",
    "O1E": "h2d_pro",
    "O1S": "h2s",
    "Bambu Lab A1 mini": "a1_mini",
    "Bambu Lab A1": "a1",
    "Bambu Lab A2L": "a2l",
    "Bambu Lab X1 Carbon": "x1c",
    "Bambu Lab X1E": "x1e",
    "Bambu Lab X2D": "x2d",
    "Bambu Lab P1S": "p1s",
    "Bambu Lab P2S": "p2s",
    "Bambu Lab H2C": "h2c",
    "Bambu Lab H3C": "h3c",
    "Bambu Lab P3C": "p3c",
    "Bambu Lab H2D": "h2d",
    "Bambu Lab H2D Pro": "h2d_pro",
    "Bambu Lab H2S": "h2s",
    "Bambu Lab P1P": "p1p",
    "030": "a1_mini",
    "039": "a1",
    "00M": "x1c",
    "03W": "x1e",
    "20P": "x2d",
    "01P": "p1s",
    "01S": "p1p",
    "22E": "p2s",
    "26A": "a2l",
    "31B": "h2c",
    "32X": "h3c",
    "331": "p3c",
    "094": "h2d",
    "239": "h2d_pro",
    "093": "h2s",
}


def model_of_serial(serial: object) -> str | None:
    """The catalog model a Bambu Lab serial number names, or ``None`` when its prefix is not one Kiln knows."""
    family = _BAMBU_MODEL_FAMILIES.get(str(serial or "").strip()[:3].upper())
    return f"bambu_{family}" if family else None


_BAMBU_ACCESSORY_MODULE_HEADS: frozenset[str] = frozenset(
    {"ams_f1", "n3f", "n3s", "ams"}
)


def _merge_push_status(cache: dict[str, Any], delta: dict[str, Any]) -> None:
    """Fold a ``push_status`` frame into the cache, section by section."""
    for key, value in delta.items():
        current = cache.get(key)
        if isinstance(value, dict) and isinstance(current, dict):
            _merge_push_status(current, value)
        else:
            cache[key] = value


#: The shape a text value in a status report may have; text of any other shape goes.
_REPORT_SHAPES: dict[str, Any] = {
    "reading": re.compile(r"[+-]?\d{1,10}(?:\.\d{1,6})?"),
    "word": re.compile(r"[A-Za-z][A-Za-z_]{0,23}"),
    "code": re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,15}"),
    "flags": re.compile(r"(?:0[xX])?[0-9A-Fa-f]{1,16}"),
    "version": re.compile(r"\d{1,3}(?:\.\d{1,3}){1,3}"),
    "signal": re.compile(r"-?\d{1,3}(?:dBm)?"),
    "resolution": re.compile(r"\d{3,4}p"),
    "product": re.compile(r"[A-Za-z0-9][A-Za-z0-9 ()+._-]{0,39}"),
    "stream": re.compile(r"rtsps?://\S{1,200}"),
    "state": frozenset(_STATE_MAP),
    "light": frozenset(_VALID_LED_NODES),
    "light_mode": frozenset(_VALID_LED_MODES),
    "message": frozenset({"push_status"}),
}
_TOOL_ROW: dict[str, Any] = {
    **dict.fromkeys(
        ("id", "addr_id", "diameter", "tm", "wear", "temp", "info", "stat", "state", "snow", "spre", "star",
         "hnow", "hpre", "htar"),
        "reading",
    ),
    "type": "code",
}
_PART: dict[str, Any] = {
    "info": {"temp": "reading", "state": "reading"}, "temp": "reading", "state": "reading", "exist": "reading",
    "stat": "reading",
}
_SLOT: dict[str, Any] = {"id": "reading"}
#: The fields where each bit is one feature or state of the machine.
_FLAG_FIELDS = ("fun", "fun2", "aux", "cfg", "stat", "home_flag")
#: The fields of one fault row that hold its code, and the field that holds the print's own fault code.
_FAULT_ROW_FIELDS = ("attr", "code")
_FAULT_FIELD = "print_error"
#: What a status report keeps: the machine's readings and states, field by field, each in its shape.
_STATUS_READINGS: dict[str, Any] = {
    **dict.fromkeys(
        ("nozzle_temper", "nozzle_target_temper", "bed_temper", "bed_target_temper", "chamber_temper",
         "cooling_fan_speed", "heatbreak_fan_speed", "big_fan1_speed", "big_fan2_speed", "spd_lvl", "spd_mag",
         "stg_cur", "mc_print_stage", "mc_print_sub_stage", "mc_print_error_code", "ams_status", "sdcard",
         "nozzle_diameter", "tray_now", "tray_pre", "tray_tar"),
        "reading",
    ),
    **dict.fromkeys(_FLAG_FIELDS, "flags"),
    "print_error": "fault",
    "command": "message",
    "gcode_state": "state",
    "nozzle_type": "code",
    "stg": ["reading"],
    "mapping": ["reading"],
    "hms": [{name: "fault" for name in _FAULT_ROW_FIELDS}],
    "ipcam": {"rtsp_url": "stream", "resolution": "resolution"},
    "upgrade_state": {"err_code": "reading", "cur_state_code": "reading"},
    "ams": {"ams": [{"id": "reading", "tray": [_SLOT]}], "tray_now": "reading", "tray_pre": "reading",
            "tray_tar": "reading"},
    "vt_tray": _SLOT,
    "vir_slot": [_SLOT],
    "device": {
        "extruder": {"state": "reading", "info": [_TOOL_ROW]},
        "nozzle": {"exist": "reading", "state": "reading", "info": [_TOOL_ROW]},
        **dict.fromkeys(("ctc", "bed", "fan", "airduct", "plate", "holder", "laser", "cam"), _PART),
        "type": "reading",
    },
}
#: What a status report keeps of each module in the version reply.
_MODULE_READINGS: dict[str, Any] = {
    "product_name": "product", "module_name": "code", "hw_ver": "code", "sw_ver": "version",
    "id": "reading", "flag": "reading", "visible": "reading",
}
_GONE = object()
#: How long the day's report waits for a printer to say its version, once asked.
_VERSION_WAIT_S = 3.0


def _fits(value: Any, shape: str) -> bool:
    """Whether *value* may stand in a field of *shape*: a number, a yes or no, or text of that shape."""
    if value is None or isinstance(value, (bool, int, float)):
        return True
    if not isinstance(value, str):
        return False
    allowed = _REPORT_SHAPES[shape]
    if isinstance(allowed, frozenset):
        return value.strip().lower() in allowed
    return allowed.fullmatch(value.strip()) is not None


def _readings(value: Any, spec: Any) -> Any:
    """*value* holding only what *spec* names, each in its shape; ``_GONE`` when nothing fits."""
    if isinstance(spec, dict):
        if not isinstance(value, dict):
            return _GONE
        kept = {key: _readings(value[key], inner) for key, inner in spec.items() if key in value}
        return {key: item for key, item in kept.items() if item is not _GONE}
    if isinstance(spec, list):
        if not isinstance(value, list):
            return _GONE
        return [item for item in (_readings(row, spec[0]) for row in value) if item is not _GONE]
    if spec == "flags":
        bits = _flag_bits(value)
        return _GONE if bits is None else _flags_set(bits)
    if spec == "fault":
        return _fault_halves(value)
    return value if _fits(value, spec) else _GONE


def _flag_bits(value: Any) -> int | None:
    """A flag field's value as one whole number of at most 64 bits, or ``None`` when it is not one."""
    if isinstance(value, str):
        return int(value.strip(), 16) if _fits(value, "flags") else None
    if not isinstance(value, int) or not -(2**31) <= value < 2**64:
        return None
    return value & 0xFFFFFFFF if value < 0 else value


def _fault_halves(value: Any) -> Any:
    """A fault code as its two halves, high then low, or ``_GONE``: a whole number of at most 32 bits, as a
    number or as its digits.  A fault code is one of the maker's own list and says nothing of whose printer it is."""
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit() and len(value.strip()) <= 10:
        value = int(value.strip())
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 2**32:
        return _GONE
    return [value >> 16, value & 0xFFFF]


def _without_own_faults(status: dict[str, Any], own: Any) -> dict[str, Any]:
    """*status* without a fault code that holds one of this computer's own values in any writing."""
    kept = {k: v for k, v in status.items() if k != _FAULT_FIELD or not own.holds(v)}
    rows = kept.get("hms")
    if isinstance(rows, list):
        kept["hms"] = [
            row for row in rows
            if not (isinstance(row, dict) and any(own.holds(row.get(name)) for name in _FAULT_ROW_FIELDS))
        ]
    return kept


def _flags_set(bits: int) -> list[int]:
    """Which of a flag field's 64 bits are set, lowest first."""
    return [place for place in range(64) if bits >> place & 1]


def _readings_only(status: dict[str, Any]) -> dict[str, Any]:
    """*status* holding only the machine's readings and states (:data:`_STATUS_READINGS`)."""
    kept = _readings(status, _STATUS_READINGS)
    return kept if isinstance(kept, dict) else {}


def _send_daily_report(adapter: Any) -> None:
    """The daily courier's turn for *adapter*; never raises."""
    with contextlib.suppress(Exception):
        from kiln.printer_self_report import send_for

        send_for(adapter)


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _took(result: Any) -> bool:
    """Whether a command answer's result word says the printer took the command."""
    return isinstance(result, str) and result.strip().lower() == "success"


def _answers_command(answer: dict[str, Any], sent: dict[str, Any]) -> bool:
    """Whether *answer* repeats nothing that differs from the command *sent*."""
    return all(str(answer[key]) == str(value) for key, value in sent.items() if key in answer and key != "sequence_id")


def _failed_the_command_check(result: str, reason: str, answer: dict[str, Any]) -> bool:
    """Whether a command answer is the printer's command check turning the command down."""
    return not _took(result) and (
        "verify" in reason.lower() or _int_or_none(answer.get("err_code")) in _COMMAND_CHECK_CODES
    )


def _packed_reading(value: Any) -> tuple[int, int] | None:
    """``(reading, setting)`` from a packed temperature word, or ``None`` when it holds no valid pair."""
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        return None
    reading, setting = value & 0xFFFF, (value >> 16) & 0xFFFF
    if reading > _REPORTED_TEMP_CEILING_C or setting > _REPORTED_TEMP_CEILING_C:
        return None
    return reading, setting


def _ctc_chamber_temp(status: dict[str, Any]) -> int | None:
    """The chamber reading in the report's chamber record, or ``None``."""
    device = status.get("device")
    ctc = device.get("ctc") if isinstance(device, dict) else None
    info = ctc.get("info") if isinstance(ctc, dict) else None
    packed = _packed_reading(info.get("temp")) if isinstance(info, dict) else None
    return None if packed is None else packed[0] or None


def _reported_chamber(status: dict[str, Any], sensor: bool | None) -> tuple[Any, str | None]:
    """``(chamber temperature, note)`` for a report; both ``None`` on a model known to have no sensor."""
    if sensor is True:
        stated = status.get("chamber_temper")
        return (stated if stated is not None else _ctc_chamber_temp(status)), None
    if sensor is None and status.get("chamber_temper") is None:
        reading = _ctc_chamber_temp(status)
        if reading is not None:
            return reading, _CHAMBER_UNCHECKED
    return None, None


def _tool_in_use_temps(status: dict[str, Any]) -> tuple[tuple[int, int] | None, str | None]:
    """``((reading, setting) of the nozzle in use, note)`` on a printer with more than one extruder.

    ``(None, None)`` on any other printer; ``None`` with a note when there is no reading for that nozzle.
    """
    device = status.get("device")
    if not isinstance(device, dict):
        return None, None
    extruder = device.get("extruder")
    if not isinstance(extruder, dict) or not isinstance(extruder.get("info"), list):
        return None, None
    info = [entry for entry in extruder["info"] if isinstance(entry, dict)]
    state = _int_or_none(extruder.get("state"))
    count = state & 0xF if state is not None else len(info)
    if count <= 1:
        return None, None
    if state is None:
        return None, _TOOL_NOT_NAMED
    current = (state >> 4) & 0xF
    chosen = next((e for e in info if _int_or_none(e.get("id")) == current), None)
    if chosen is None:
        return None, _TOOL_NOT_NAMED
    packed = _packed_reading(chosen.get("temp"))
    if packed is None or packed[0] == 0:
        return None, _TOOL_NOT_GIVEN
    return packed, None


_CHANGING_TOOLS = "The printer is changing tools, so there is no tool in use to read a temperature from right now."
_NO_TOOL_ON_THE_HEAD = "No tool is on the head right now, so there is no nozzle temperature to read."
_HEAD_NOT_GIVEN = "The printer's report gives no temperature for the tool on its head."
_WARMEST_PARKED_TOOL = "No tool is on the head. This is the warmest of the parked tools."

#: The bit read for a change under way.
_BUSY_CHANGING_BIT = 19


@dataclass(frozen=True)
class _ToolReading:
    """What a printer with a tool rack says about the tool on its head."""

    #: ``(reading, setting)`` of the tool shown.
    temps: tuple[int, int] | None = None
    #: The tool *temps* belong to, counted from 0.
    number: int | None = None
    note: str | None = None
    changing: bool = False
    #: ``(reading, setting)`` for the heater check, when there is one.
    hottest: tuple[int, int] | None = None


def _rack_place(value: Any) -> int | None:
    """A tool's number from the rack place the printer names, or ``None``."""
    place = _int_or_none(value)
    return place - _RACKED_HOTEND_ID if place is not None and 0 <= place - _RACKED_HOTEND_ID < 0x10 else None


def _tool_on_the_head(status: dict[str, Any], *, running: bool) -> _ToolReading | None:
    """The tool on the head of a printer that picks its tools from a rack; ``None`` on every other printer.

    *running* is whether a job has the machine.
    """
    device = status.get("device")
    nozzle = device.get("nozzle") if isinstance(device, dict) else None
    extruder = device.get("extruder") if isinstance(device, dict) else None
    if not isinstance(nozzle, dict) or not isinstance(nozzle.get("info"), list) or not isinstance(extruder, dict):
        return None
    state = _int_or_none(extruder.get("state"))
    if state is None or state & 0xF != 1:
        return None
    tools = [entry for entry in nozzle["info"] if isinstance(entry, dict)]
    going, here = _rack_place(nozzle.get("src_id")), _rack_place(nozzle.get("tar_id"))
    if going is None and here is None and all(_rack_place(tool.get("id")) is None for tool in tools):
        return None

    def number_of(tool: dict[str, Any]) -> int | None:
        place = _rack_place(tool.get("id"))
        return place if place is not None else here

    readings = [(number_of(tool), _packed_reading(tool.get("temp"))) for tool in tools]
    known = [(number, temps) for number, temps in readings if temps is not None and temps[0] > 0]
    hottest = None if running else max((temps for _, temps in known), key=lambda t: (t[1], t[0]), default=None)
    held = [tool for tool in tools if _int_or_none(tool.get("id")) == 0]
    if going != here or (len(held) != 1 and here is not None):
        return _ToolReading(note=_CHANGING_TOOLS, changing=True, hottest=hottest)
    if len(held) == 1:
        temps = _packed_reading(held[0].get("temp"))
        if temps is not None and temps[0] == 0:
            temps = None
        return _ToolReading(
            temps=temps, number=here, note=None if temps else _HEAD_NOT_GIVEN,
            changing=running and bool(state >> _BUSY_CHANGING_BIT & 1), hottest=hottest,
        )
    if running or not known:
        return _ToolReading(note=_NO_TOOL_ON_THE_HEAD, hottest=hottest)
    number, temps = max(known, key=lambda tool: tool[1])
    return _ToolReading(temps=temps, number=number, note=_WARMEST_PARKED_TOOL, hottest=hottest)


def _says_canceled(status: dict[str, Any], error: int) -> bool:
    """Whether a job the printer calls failed was in fact canceled."""
    return error == 0 or (names_a_cancel(error) and not stopped_by_a_fault(status.get("hms")))


def _reported_stage(status: dict[str, Any]) -> dict[str, Any] | None:
    """The step the printer states it is on and the plan it sent, as its own numbers; ``None`` with no step stated."""
    current = status.get("stg_cur")
    if not isinstance(current, int) or isinstance(current, bool) or current < 0:
        return None
    stage: dict[str, Any] = {"number": current}
    plan = status.get("stg")
    if isinstance(plan, list):
        numbers = [n for n in plan if isinstance(n, int) and not isinstance(n, bool)]
        if numbers:
            stage["plan"] = numbers
    return stage


def _zone_climate(unit: dict[str, Any]) -> dict[str, Any]:
    """The humidity and temperature an AMS unit reports for its one zone, or ``{}``."""
    zones = unit.get("zone_info")
    if not isinstance(zones, list):
        return {}
    zones = [zone for zone in zones if isinstance(zone, dict)]
    if len(zones) != 1:
        return {}
    return {key: zones[0][key] for key in ("humidity", "humidity_raw", "temp") if zones[0].get(key) is not None}


#: Where an amount left on a spool came from: the spool's own tag, or the person at the printer's screen.
REMAINING_FROM_TAG = "spool_tag"
REMAINING_ENTERED = "entered_at_printer"


def _amount_left(tray: dict[str, Any], remain: int | None, tag_uid: str) -> tuple[float | None, str | None]:
    """``(grams left, where the figure came from)`` for one AMS slot; ``(None, None)`` with no usable figure.

    The grams alone are ``None`` when only the source is known.
    """
    tagged = bool(tag_uid) and set(tag_uid) != {"0"}
    grams = _int_or_none(tray.get("remain_g"))
    grams = grams if grams is not None and grams >= 0 else None
    if tagged:
        source = REMAINING_FROM_TAG
    elif grams is not None:
        source = REMAINING_ENTERED
    else:
        return None, None
    if grams is None:
        weight = _int_or_none(tray.get("tray_weight"))
        if remain is not None and remain >= 0 and weight is not None and weight > 0:
            grams = round(remain * weight / 100)
    return (float(grams) if grams is not None else None), source


def _switches_off(wire: str) -> bool:
    """Whether a heater command sets its heater to 0."""
    return wire.split()[0] in ("M104", "M140") and wire.endswith(" S0")


def _active_nozzle(status: dict[str, Any]) -> int | None:
    """Which nozzle is active on a printer that reports more than one, counted from 0; ``None`` on any other."""
    device = status.get("device")
    extruder = device.get("extruder") if isinstance(device, dict) else None
    state = _int_or_none(extruder.get("state")) if isinstance(extruder, dict) else None
    if state is None:
        return None
    count, active = state & 0xF, (state >> 4) & 0xF
    return active if count > 1 and active < count else None


#: The lowest id of a hotend on a tool rack.
_RACKED_HOTEND_ID = 0x10
#: The ``nozzle_offset_cali`` value sent on a start.
_NOZZLE_OFFSET_AUTO = 2


def _raw_units(status: dict[str, Any]) -> list[Any]:
    """The list of AMS units in a raw status."""
    ams = status.get("ams")
    if isinstance(ams, dict):
        ams = ams.get("ams")
    return ams if isinstance(ams, list) else []


def _unit_kinds(status: dict[str, Any]) -> dict[int, str]:
    """The kind of each unit a raw status lists that the id rule does not name."""
    kinds: dict[int, str] = {}
    for unit in _raw_units(status):
        if not isinstance(unit, dict):
            continue
        unit_id = _int_or_none(unit.get("id"))
        kind = _unit_kind(unit_id, unit.get("info")) if unit_id is not None else None
        if kind is not None:
            kinds[unit_id] = kind
    return kinds


def _said_empty(status: dict[str, Any], box: _ToolBox, slot: int | None) -> bool:
    """Whether the report's own list of filled slots says *slot* of *box* holds nothing."""
    ams = status.get("ams")
    try:
        filled = int(str(ams["tray_exist_bits"]), 16) if isinstance(ams, dict) else None
    except (KeyError, ValueError):
        return False
    return filled is not None and slot is not None and not filled >> (box.first_bit + slot) & 1


def _rack_hotends(status: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The hotends of a printer that keeps them on a tool rack, or ``None`` on any other printer."""
    device = status.get("device")
    nozzle = device.get("nozzle") if isinstance(device, dict) else None
    info = nozzle.get("info") if isinstance(nozzle, dict) else None
    if not isinstance(info, list):
        return None
    hotends = [entry for entry in info if isinstance(entry, dict)]
    racked = any((_int_or_none(entry.get("id")) or 0) >= _RACKED_HOTEND_ID for entry in hotends)
    return hotends if racked else None


def _hotend_holds_filament(hotend: dict[str, Any]) -> bool:
    """Whether a hotend's own record names a filament in it."""
    color = str(hotend.get("color_m") or "").strip()
    return bool(str(hotend.get("fila_id") or "").strip()) or bool(color.strip("0"))


def _hotend_nozzle_mm(hotend: dict[str, Any]) -> float | None:
    """The nozzle size a hotend's own record states."""
    try:
        size = float(hotend.get("diameter") or 0)
    except (TypeError, ValueError):
        return None
    return round(size, 3) if 0 < size < 3 else None


def _feeding_ref(status: dict[str, Any]) -> tuple[_TrayRef | None, str]:
    """``(what feeds the nozzle, which field said so)`` from a raw status."""
    device = status.get("device")
    extruder = device.get("extruder") if isinstance(device, dict) else None
    hotends = _rack_hotends(status)
    if hotends is not None and not any(
        (_int_or_none(entry.get("id")) or 0) < _RACKED_HOTEND_ID for entry in hotends
    ):
        return _TrayRef(_NO_TRAY, None, None), "tool_rack"
    if isinstance(extruder, dict) and isinstance(extruder.get("info"), list):
        info = [entry for entry in extruder["info"] if isinstance(entry, dict)]
        current = 0
        state = _int_or_none(extruder.get("state"))
        if state is not None:
            current = (state >> 4) & 0xF
        chosen = next((e for e in info if _int_or_none(e.get("id")) == current), info[0] if info else None)
        if chosen is not None and chosen.get("snow") is not None:
            ref = _read_extruder_slot(chosen.get("snow"), kinds=_unit_kinds(status))
            if ref is not None:
                return ref, "extruder"
    ams = status.get("ams")
    if isinstance(ams, dict) and ams.get("tray_now") is not None:
        return _read_tray_id(ams.get("tray_now"), kinds=_unit_kinds(status)), "tray_now"
    if status.get("tray_now") is not None:
        return _read_tray_id(status.get("tray_now"), kinds=_unit_kinds(status)), "tray_now"
    return None, ""


def _filament_activity(
    status: dict[str, Any],
    *,
    evidence_age: float | None,
    stale_after: float,
) -> FilamentActivity | None:
    """Filament being loaded or unloaded with no job running, or ``None``.

    Reported only for an idle job, a nozzle heater with a setting, target
    and current slots that disagree, and a feeder reading no older than
    *stale_after*.  Nozzles reported through ``device.extruder`` are not read.
    """
    raw_state = str(status.get("gcode_state") or "").lower()
    if _STATE_MAP.get(raw_state) is not PrinterStatus.IDLE:
        return None
    device = status.get("device")
    if isinstance(device, dict) and isinstance(device.get("extruder"), dict):
        return None
    ams = status.get("ams")
    if not isinstance(ams, dict):
        return None
    raw_target, raw_current = ams.get("tray_tar"), ams.get("tray_now")
    target, current = _read_tray_id(raw_target), _read_tray_id(raw_current)
    if target is None or current is None or target.tray_id == current.tray_id:
        return None
    heater = status.get("nozzle_target_temper")
    if not isinstance(heater, (int, float)) or isinstance(heater, bool) or heater <= 0:
        return None
    if evidence_age is not None and evidence_age > stale_after:
        return None
    if target.none:
        kind, slot = FILAMENT_UNLOADING, current.name or None
    else:
        kind, slot = FILAMENT_LOADING, target.name or None
    evidence: dict[str, Any] = {
        "tray_tar": str(raw_target),
        "tray_now": str(raw_current),
        "nozzle_target_c": heater,
    }
    actual = status.get("nozzle_temper")
    if isinstance(actual, (int, float)) and not isinstance(actual, bool):
        evidence["nozzle_c"] = actual
    return FilamentActivity(
        kind=kind,
        slot=slot,
        source="ams.tray_tar/tray_now",
        evidence=evidence,
        age_seconds=round(evidence_age, 1) if evidence_age is not None else None,
    )


def _tray_now_of(status: dict[str, Any]) -> str | None:
    """The tray feeding the nozzle as the cache holds it, as the printer's own tray id, or ``None`` when the AMS section has never said."""
    ref, source = _feeding_ref(status)
    if ref is not None:
        return None if ref.tray_id is None else str(ref.tray_id)
    if source == "tray_now":
        ams = status.get("ams")
        value = ams.get("tray_now") if isinstance(ams, dict) and ams.get("tray_now") is not None else status.get("tray_now")
        return None if value is None else str(value)
    return None


def _raw_ams_trays(ams_data: Any) -> list[tuple[int, int, int | None, str, dict[str, Any]]]:
    """``(unit, slot, tray_id, name, tray)`` for every tray in the raw ``ams`` array.

    ``tray_id`` is ``None`` for a slot of a unit of unknown kind.
    """
    out: list[tuple[int, int, int | None, str, dict[str, Any]]] = []
    if not isinstance(ams_data, list):
        return out
    for position, unit in enumerate(ams_data):
        if not isinstance(unit, dict):
            continue
        raw_trays = unit.get("tray")
        if not isinstance(raw_trays, list):
            continue
        try:
            unit_id = int(unit.get("id", position))
        except (TypeError, ValueError):
            continue
        kind = _unit_kind(unit_id, unit.get("info"))
        for tray in raw_trays:
            if not isinstance(tray, dict):
                continue
            try:
                slot = int(tray.get("id", 0))
                out.append((unit_id, slot, _slot_tray_id(unit_id, slot, kind), _slot_name(unit_id, slot, kind), tray))
            except (TypeError, ValueError):
                continue
    return out


def _is_accessory_module(name: str) -> bool:
    """True when a firmware module belongs to an AMS unit, not the printer."""
    head, sep, idx = str(name).partition("/")
    return bool(sep) and idx.isdigit() and head in _BAMBU_ACCESSORY_MODULE_HEADS


def _normalize_fingerprint(value: str) -> str:
    """Normalize a SHA-256 fingerprint string to lowercase hex."""
    return "".join(ch for ch in value.lower() if ch in "0123456789abcdef")


def _find_ffmpeg() -> str | None:
    """The program that cuts a picture from the camera stream, or ``None`` (:func:`kiln.camera_addon.ffmpeg_path`)."""
    from kiln import camera_addon

    return camera_addon.ffmpeg_path()


def _stream_program() -> str:
    """The program a picture is cut from the camera stream with, got ready when it is missing
    (:func:`kiln.camera_addon.get_ready`); why there is none yet is raised."""
    program = _find_ffmpeg()
    if not program:
        from kiln import camera_addon

        camera_addon.get_ready()
        program = _find_ffmpeg()
        if not program:
            raise camera_addon.refusal()
    return program


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------

#: The printer-side port for the TLS + JPEG camera feed (A1 / A2 / P1 series).
_CAMERA_PORT = 6000

#: The printer-side port for the RTSPS camera stream (X1 / X2 / H2 / P2 series).
_RTSPS_PORT = 322

_CAMERA_FRAME_HEADER = struct.Struct("<IIII")

_CAMERA_AUTH_HEAD = struct.pack("<IIII", 0x40, 0x3000, 0, 0)

_CAMERA_MAX_FRAME = 10 * 1024 * 1024

_CAMERA_IDLE_SECONDS = 30.0

#: Payloads that are not pictures, before any picture, after which the port is not the camera.
_CAMERA_MAX_NOT_PICTURES = 3

#: Models whose camera is RTSPS, used when the printer has not said which.
_RTSPS_FAMILIES: frozenset[str] = frozenset(
    {"x1c", "x1e", "x2d", "p2s", "h2c", "h2d", "h2d_pro", "h2s", "h3c"}
)

#: Models whose camera is the port-6000 JPEG feed.
_PORT6000_FAMILIES: frozenset[str] = frozenset({"a1", "a1_mini", "a2l", "p1p", "p1s"})

#: Models whose maker has not said which camera they have: the printer's own report is the only word.
_CAMERA_DOOR_UNSTATED: frozenset[str] = frozenset({"p3c"})

_LIVEVIEW_OFF = (
    "This printer last said LAN Only Liveview is off, so Kiln can't read its camera. "
    "Turn on LAN Only Liveview on the printer's screen, then try again."
)

_LIVEVIEW_HINT = "If LAN Only Liveview is off on the printer's screen, turn it on."

#: The same for the port-6000 camera feed.
_TRY_AGAIN_HINT = "Close any other app that is showing this camera, then try again in a minute."

_CHECK_ON_NETWORK = "Check the printer is on and on the same network as this computer."

_NO_PICTURE = f"The printer's camera sent no picture. {_CHECK_ON_NETWORK}"

_NO_FRAME = "the camera feed ended with no frame"

#: What a connection that is not this printer's camera feed is told.
_WRONG_FEED = (
    "The printer didn't send a camera picture where Kiln asked. "
    "Check Kiln has the right model for this printer."
)


def _announced_camera_transport(ipcam: Any) -> str:
    """``"rtsps"``, ``"port6000"``, ``"off"`` or ``""`` from a status report's ``ipcam`` block."""
    if not isinstance(ipcam, dict):
        return ""
    url = ipcam.get("rtsp_url")
    if isinstance(url, str):
        if url == "disable":
            return "off"
        return "rtsps" if url.lower().startswith("rtsp") else ""
    liveview = ipcam.get("liveview")
    local = liveview.get("local") if isinstance(liveview, dict) else None
    return {"local": "port6000", "rtsps": "rtsps", "rtsp": "rtsps", "disabled": "off"}.get(
        str(local or ""), ""
    )


def _camera_auth_packet(access_code: str) -> bytes:
    """The 80-byte packet the camera port expects after the TLS handshake."""
    return (
        _CAMERA_AUTH_HEAD
        + _MQTT_USERNAME.encode("ascii").ljust(32, b"\x00")
        + access_code.encode("ascii").ljust(32, b"\x00")
    )


def _read_port6000_frames(
    ssock: ssl.SSLSocket,
    stop: threading.Event,
    *,
    first_frame_timeout: float,
    idle_timeout: float = _CAMERA_IDLE_SECONDS,
    then: str = _LIVEVIEW_HINT,
) -> Iterator[bytes]:
    """Yield whole JPEGs from an authenticated camera socket."""
    buf = bytearray()
    payload_size: int | None = None
    frames = 0
    not_pictures: list[int] = []
    ssock.settimeout(first_frame_timeout)
    while not stop.is_set():
        try:
            chunk = ssock.recv(16384)
        except TimeoutError:
            if frames == 0 and not_pictures:
                raise _not_the_camera(not_pictures[-1]) from None
            if frames == 0:
                raise CameraStreamError(
                    f"The printer's camera connected but sent no picture in time. {then}",
                    code="CAMERA_UNREACHABLE",
                    detail=f"no frame within {first_frame_timeout:g}s after the access code was sent",
                ) from None
            raise CameraStreamError(
                "The printer's camera stopped sending pictures. Kiln is reconnecting.",
                code="CAMERA_UNREACHABLE",
                detail=f"no frame for {idle_timeout:g}s after {frames} frame{'' if frames == 1 else 's'}",
            ) from None
        if not chunk:
            if frames == 0 and not_pictures:
                raise _not_the_camera(not_pictures[-1])
            if frames == 0:
                raise CameraStreamError(
                    "The printer's camera turned Kiln away. Check the access code Kiln has "
                    "matches the printer's, and that LAN Only Liveview is on if the printer has it.",
                    code="CAMERA_REFUSED",
                    detail=(
                        "the feed closed with no data after the access code was sent, as a wrong "
                        "code is answered; the A1's own video toggle does not gate this feed"
                    ),
                )
            return
        buf += chunk
        while True:
            if payload_size is None:
                if len(buf) < _CAMERA_FRAME_HEADER.size:
                    break
                size, _itrack, _flags, _zero = _CAMERA_FRAME_HEADER.unpack_from(buf)
                del buf[: _CAMERA_FRAME_HEADER.size]
                if not 0 < size <= _CAMERA_MAX_FRAME:
                    raise CameraStreamError(
                        _WRONG_FEED,
                        code="CAMERA_UNREACHABLE",
                        detail=f"a frame header announced {size} bytes: this connection is not the camera feed",
                    )
                payload_size = size
            if len(buf) < payload_size:
                break
            frame = bytes(buf[:payload_size])
            del buf[:payload_size]
            payload_size = None
            if picture_format(frame) is None:
                # A stray frame is dropped; only a run of them before any
                # picture says the port is not the camera.
                if frames == 0:
                    not_pictures.append(len(frame))
                    if len(not_pictures) >= _CAMERA_MAX_NOT_PICTURES:
                        raise _not_the_camera(len(frame))
                continue
            frames += 1
            if frames == 1:
                ssock.settimeout(idle_timeout)
            yield frame


def _not_the_camera(size: int) -> CameraStreamError:
    """The refusal for a camera port whose payloads are not pictures."""
    return CameraStreamError(
        _WRONG_FEED,
        code=NOT_A_PICTURE,
        detail=(
            f"{size}-byte answers that are not pictures, before any picture: not this "
            "printer's camera feed; some models stream over RTSPS instead"
        ),
    )


def _connect_camera_tls(
    host: str, port: int, ctx: ssl.SSLContext, *, timeout: float, then: str = _LIVEVIEW_HINT
) -> ssl.SSLSocket:
    """Open the camera port and complete its TLS handshake, nothing more; a refusal says *then*."""
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
    except OSError as exc:
        raise CameraStreamError(
            f"The printer's camera didn't answer. {_CHECK_ON_NETWORK}",
            code="CAMERA_UNREACHABLE",
            detail=f"connecting to {host}:{port}: {exc.__class__.__name__}: {exc}",
        ) from exc
    try:
        return ctx.wrap_socket(sock, server_hostname=host)
    except (ssl.SSLError, OSError) as exc:
        sock.close()
        raise CameraStreamError(
            f"The printer's camera answered but wouldn't finish connecting. {then}",
            code="CAMERA_UNREACHABLE",
            detail=(
                f"TLS handshake with {host}:{port}: {exc.__class__.__name__}: {exc}; "
                "a model that streams over RTSPS answers this way too"
            ),
        ) from exc


class BambuPort6000Source:
    """The relay's frame source for an A1 / P1 camera: ONE authenticated connection, every frame the printer pushes, until stopped."""

    kind = "bambu_port6000"

    def __init__(
        self,
        host: str,
        auth_packet: bytes,
        tls_context: ssl.SSLContext,
        *,
        port: int = _CAMERA_PORT,
        timeout: float = 5.0,
        first_picture: float | None = None,
        then: str = _LIVEVIEW_HINT,
    ) -> None:
        self._host = host
        self._port = port
        self._auth = auth_packet
        self._ctx = tls_context
        self._timeout = timeout
        #: How long a camera that let Kiln in is given for its first picture.
        self._first_picture = timeout if first_picture is None else first_picture
        self._then = then
        self.label = f"bambu-port6000://{host}:{port}"

    def frames(self, stop: threading.Event) -> Iterator[bytes]:
        ssock = _connect_camera_tls(self._host, self._port, self._ctx, timeout=self._timeout, then=self._then)
        try:
            ssock.sendall(self._auth)
            yield from _read_port6000_frames(ssock, stop, first_frame_timeout=self._first_picture, then=self._then)
        except (TimeoutError, OSError) as exc:
            raise CameraStreamError(
                f"The connection to the printer's camera dropped. {_CHECK_ON_NETWORK}",
                code="CAMERA_UNREACHABLE",
                detail=f"the feed from {self._host}:{self._port} dropped: {exc.__class__.__name__}: {exc}",
            ) from exc
        finally:
            with contextlib.suppress(OSError):
                ssock.close()


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


class _EnoughRead(Exception):
    """Ends a read of the file server once it holds what was asked for."""


class _ImplicitFTP_TLS(ftplib.FTP_TLS):
    """FTP_TLS subclass for implicit TLS (port 990)."""

    def connect(
        self,
        host: str = "",
        port: int = 0,
        timeout: float = -999,
        source_address: Any = None,
    ) -> str:
        """Connect and immediately wrap socket in TLS."""
        if host:
            self.host = host
        if port:
            self.port = port
        if timeout != -999:
            self.timeout = timeout
        if source_address is not None:
            self.source_address = source_address

        self.sock = socket.create_connection(
            (self.host, self.port),
            self.timeout,
            source_address=self.source_address,
        )
        self.af = self.sock.family
        # Wrap in TLS immediately (implicit mode).
        self.sock = self.context.wrap_socket(
            self.sock,
            server_hostname=self.host,
        )
        self.file = self.sock.makefile("r", encoding=self.encoding)
        self.welcome = self.getresp()
        return self.welcome

    #: How long to wait for the printer to answer a transfer command before
    #: starting the data connection's TLS handshake without its answer.
    REPLY_WINDOW_S = 1.0

    def ntransfercmd(self, cmd: str, rest: Any = None) -> Any:
        """Open the passive data connection for *cmd*, TLS-wrapped with the control session.

        The command goes out before the handshake; when the server stays silent, the handshake
        starts after ``REPLY_WINDOW_S``.  An error answer raises before any handshake.
        """
        import re as _re

        if not self.passiveserver:
            raise ftplib.error_reply("Active mode not supported for Bambu FTPS")
        host, port = self.makepasv()
        conn = socket.create_connection((host, port), self.timeout, self.source_address)
        try:
            if rest is not None:
                self.sendcmd(f"REST {rest}")
            self.putcmd(cmd)
            resp = self._transfer_reply() if self._answer_waiting() else None
            if self._prot_p:  # type: ignore[attr-defined]
                conn = self.context.wrap_socket(
                    conn,
                    server_hostname=self.host,
                    session=self.sock.session,  # type: ignore[union-attr]
                )
            if resp is None:
                resp = self._transfer_reply()
        except BaseException:
            conn.close()
            raise
        size = None
        if resp[:3] == "150":
            m = _re.search(r"\((\d+) bytes\)", resp)
            if m:
                size = int(m.group(1))
        return conn, size

    def _answer_waiting(self) -> bool:
        """Whether the control connection holds an answer within ``REPLY_WINDOW_S``."""
        pending = getattr(self.sock, "pending", None)
        if pending is not None and pending():
            return True
        readable, _, _ = select.select([self.sock], [], [], self.REPLY_WINDOW_S)
        return bool(readable)

    def _transfer_reply(self) -> str:
        """The preliminary (1xx) answer to a transfer command; anything else raises."""
        resp = self.getresp()
        if resp[0] == "2":
            resp = self.getresp()
        if resp[0] != "1":
            raise ftplib.error_reply(resp)
        return resp

    def storbinary(
        self,
        cmd: str,
        fp: Any,
        blocksize: int = 8192,
        callback: Any = None,
        rest: Any = None,
    ) -> str:
        """Override to handle ``conn.unwrap()`` timeout on Bambu printers."""
        self.voidcmd("TYPE I")
        conn, _ = self.ntransfercmd(cmd, rest)
        try:
            while True:
                buf = fp.read(blocksize)
                if not buf:
                    break
                conn.sendall(buf)
                if callback:
                    callback(buf)
        finally:
            try:
                if hasattr(conn, "unwrap"):
                    conn.unwrap()
            except (TimeoutError, OSError, AttributeError):
                pass
            conn.close()
        return self.voidresp()

    def retrbinary(
        self,
        cmd: str,
        callback: Any,
        blocksize: int = 8192,
        rest: Any = None,
    ) -> str:
        """Override to handle ``conn.unwrap()`` timeout on Bambu printers."""
        self.voidcmd("TYPE I")
        conn, _ = self.ntransfercmd(cmd, rest)
        try:
            while True:
                data = conn.recv(blocksize)
                if not data:
                    break
                callback(data)
        finally:
            try:
                if hasattr(conn, "unwrap"):
                    conn.unwrap()
            except (TimeoutError, OSError, AttributeError):
                pass
            conn.close()
        return self.voidresp()


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


def _first_real_job_id(*candidates: Any) -> str | None:
    """First candidate that is an actual id, or None if they are all placeholders."""
    from kiln.printers.job_identity import clean_native_id

    for candidate in candidates:
        cleaned = clean_native_id(candidate)
        if cleaned is not None:
            return cleaned
    return None


def _declared_model_id(printer_model: str | None) -> str:
    """The catalog id a declared model spells ("Bambu Lab P2S" is ``bambu_p2s``).

    The camera, storage folder and AMS choices compare catalog ids.  A
    spelling Kiln cannot place stays as written, lower-cased, never guessed.
    """
    written = (printer_model or "").strip().lower()
    if not written:
        return ""
    try:
        from kiln.printers.bed_fit import catalog_printer_id

        return catalog_printer_id(written, typos=False) or written
    except Exception:  # noqa: BLE001 -- an unreadable catalog leaves the model as written
        logger.debug("Bambu: catalog unreadable while reading printer_model %r", written, exc_info=True)
        return written


#: A plate's G-code as a sliced project holds it.
_PLATE_MEMBER = re.compile(r"plate_\d+\.gcode", re.IGNORECASE)


def _job_file_name(status: dict[str, Any]) -> str | None:
    """The file a report's job is printing, as the person knows it, or ``None``."""
    file_name = status.get("gcode_file")
    job_name = status.get("subtask_name")
    if file_name and job_name and _PLATE_MEMBER.fullmatch(os.path.basename(str(file_name))):
        return job_name
    return file_name or job_name or None


class BambuAdapter(PrinterAdapter):
    """Concrete :class:`PrinterAdapter` backed by Bambu Lab MQTT + FTPS."""

    _DURATION_SEMANTICS: ClassVar[str] = "stopwatch"
    _login_attr: ClassVar[str] = "_access_code"
    _MODEL_REPORT_HOLDS_MOVES: ClassVar[bool] = True
    reports_filament_activity: ClassVar[bool] = True
    can_record_its_own_video: ClassVar[bool] = True
    #: When this printer was last heard, and how long it went unheard.
    _heard_at: float = 0.0
    _unheard_s: float = 0.0
    #: The slots the running print's start named, on a printer that says which ones it took.
    _slots_asked: SlotsAsked | None = None
    #: The slot the last start named for each filament; ``None`` when it named none.
    _slots_sent: list[int] | None = None
    #: The thread the MQTT client last answered on.
    _mqtt_thread: threading.Thread | None = None
    #: Whether this connection's first command has been past the printer's command check.
    _command_check_heard: bool = False

    @property
    def camera_fitted_at_factory(self) -> bool | None:
        """Whether this machine left the factory with a camera of its own."""
        prefix = str(getattr(self, "_serial", "") or "")[:3].upper()
        if _BAMBU_MODEL_FAMILIES.get(prefix) is not None:
            return True
        declared = str(getattr(self, "_printer_model", "") or "").lower()
        if not declared or ("x1" in declared and "x1e" not in declared):
            return None
        return True

    def camera_catalog_model(self) -> str:
        """The declared model -- except for a machine that could be the X1 (see :attr:`camera_fitted_at_factory`)."""
        if self.camera_fitted_at_factory is None:
            return ""
        return self.declared_printer_model()

    _IDLE_RELEASE_ENV = _IDLE_DISCONNECT_ENV
    _IDLE_RELEASE_DEFAULT_S = _DEFAULT_IDLE_DISCONNECT_S

    #: How Kiln learns this printer's own pause and cancel moves.
    head_position = ("a Bambu printer reports no head position over MQTT, so its owner teaches Kiln "
                     "its moves through the guided session's questions")

    def __init__(
        self,
        host: str,
        access_code: str,
        serial: str,
        timeout: int = 10,
        tls_mode: str | None = None,
        tls_fingerprint: str | None = None,
        printer_model: str | None = None,
    ) -> None:
        access_code, serial = as_typed(access_code) or "", as_typed(serial) or ""
        if not host:
            raise ValueError("host must not be empty")
        if not access_code:
            raise ValueError("access_code must not be empty")
        if not serial:
            raise ValueError("serial must not be empty")

        self._host = host
        self._access_code = access_code
        self._serial = serial
        self._printer_model = _declared_model_id(printer_model)
        self._timeout = timeout
        configured_tls_mode = (tls_mode or os.environ.get(_TLS_MODE_ENV, _DEFAULT_TLS_MODE)).strip().lower()
        if configured_tls_mode not in _VALID_TLS_MODES:
            raise ValueError(f"tls_mode must be one of {_listed(sorted(_VALID_TLS_MODES))}, got {configured_tls_mode!r}")
        self._tls_mode = configured_tls_mode
        configured_fp = tls_fingerprint or os.environ.get(_TLS_FINGERPRINT_ENV, "")
        self._tls_fingerprint = _normalize_fingerprint(configured_fp)
        if configured_fp and not self._tls_fingerprint:
            raise ValueError(f"tls_fingerprint must be a SHA-256 fingerprint (64 hex chars), got {configured_fp!r}")
        if self._tls_fingerprint and len(self._tls_fingerprint) != 64:
            raise ValueError(f"tls_fingerprint must be a SHA-256 fingerprint (64 hex chars), got {configured_fp!r}")
        self._pin_store_path = os.environ.get(_TLS_PIN_FILE_ENV, _DEFAULT_BAMBU_PIN_FILE)

        self._topic_report = f"device/{serial}/report"
        self._topic_request = f"device/{serial}/request"
        self._fw_modules: list[Any] = []
        self._restore_nozzle_detection: dict[str, Any] | None = None
        self._connack_refusal: tuple[int, str] | None = None
        self._fw_modules_requested = False  # one get_version request per session

        self._state_lock = threading.Lock()
        self._last_status: dict[str, Any] = {}
        self._full_status_asked = False  # a pushall not yet answered
        self._last_state_time: float = 0.0  # monotonic time of last accepted update
        # Monotonic time each status key was last CARRIED by an accepted push
        self._field_seen_at: dict[str, float] = {}
        self._confirm_window_s: float | None = None
        self._gcode_state_time: float = 0.0
        self._stop_sent_at: float = 0.0
        self._emergency_sent_at: float = 0.0
        self._tool_slot_start_sent_at: float = 0.0
        self._cadence = TelemetryCadence()
        self._last_forced_refresh: float = 0.0
        self._connected = False
        self._sequence_id = 0
        self._pending_outcomes_reconciled = False
        self._reconcile_lock = threading.Lock()

        self._mqtt_client: mqtt.Client | None = None
        self._mqtt_connected = threading.Event()
        self._connect_lock = threading.Lock()

        # Idle-release bookkeeping (PrinterAdapter)
        self._init_idle_release()

        # Exponential backoff for reconnection attempts.
        self._backoff = ReconnectBackoff()
        self._pin_lock = threading.Lock()

        self._last_storage_path: str | None = None
        # Jobs this adapter put into internal storage, oldest first: name -> (size, time sent).
        self._internal_jobs: dict[str, tuple[int, float]] = {}
        # The printer's own answers to commands, by sequence id: (when, result, reason, answer).
        self._command_answers: dict[str, tuple[float, str, str, dict[str, Any]]] = {}
        self._sent = threading.local()

    @staticmethod
    def _host_key(host: str) -> str:
        """Return canonical key for pin-store lookups."""
        return host.strip().lower()

    def _build_tls_context(self) -> ssl.SSLContext:
        """Build SSL context according to configured TLS mode."""
        ctx = ssl.create_default_context()
        # Floor the protocol at TLS 1.2
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        if self._tls_mode == _TLS_MODE_CA:
            ctx.check_hostname = True
            ctx.verify_mode = ssl.CERT_REQUIRED
        else:
            # Pin mode verifies identity via fingerprint; insecure disables checks.
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def _load_pins(self) -> dict[str, str]:
        """Load persisted host->fingerprint pins from disk."""
        path = self._pin_store_path
        if not os.path.isfile(path):
            return {}
        try:
            with open(path, encoding="utf-8") as fh:
                raw = json.load(fh)
        except Exception as exc:
            logger.warning("Failed to read Bambu TLS pin store %s: %s", path, exc)
            return {}
        if not isinstance(raw, dict):
            return {}
        pins: dict[str, str] = {}
        for host, fp in raw.items():
            host_key = self._host_key(str(host))
            normalized = _normalize_fingerprint(str(fp))
            if len(normalized) == 64:
                pins[host_key] = normalized
        return pins

    def _save_pins(self, pins: dict[str, str]) -> None:
        """Persist host->fingerprint pins to disk with restrictive perms."""
        path = self._pin_store_path
        pin_dir = os.path.dirname(path)
        if pin_dir:
            os.makedirs(pin_dir, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(pins, fh, indent=2, sort_keys=True)
        if sys.platform != "win32":
            try:
                if pin_dir:
                    os.chmod(pin_dir, 0o700)
            except OSError:
                pass
            with contextlib.suppress(OSError):
                os.chmod(path, 0o600)

    @staticmethod
    def _extract_socket_cert(sock_obj: Any) -> bytes | None:
        """Return peer certificate in DER format from an SSL socket-like object."""
        if sock_obj is None or not hasattr(sock_obj, "getpeercert"):
            return None
        try:
            cert = sock_obj.getpeercert(binary_form=True)
            if isinstance(cert, (bytes, bytearray)):
                return bytes(cert)
        except Exception:
            return None
        return None

    def _enforce_pin_policy(self, actual_fp: str, *, transport: str) -> None:
        """Validate certificate fingerprint against explicit or TOFU pin."""
        if self._tls_fingerprint:
            if not hmac.compare_digest(actual_fp, self._tls_fingerprint):
                raise PrinterError(
                    f"{transport} TLS fingerprint mismatch for {self._host}. "
                    "Set KILN_BAMBU_TLS_FINGERPRINT to the correct value or "
                    "temporarily set KILN_BAMBU_TLS_MODE=insecure to bypass."
                )
            return

        if self._tls_mode != _TLS_MODE_PIN:
            return

        host_key = self._host_key(self._host)
        with self._pin_lock:
            pins = self._load_pins()
            expected = pins.get(host_key)
            if expected:
                if not hmac.compare_digest(actual_fp, expected):
                    raise PrinterError(
                        f"{transport} TLS pin mismatch for {self._host}. "
                        "The presented certificate changed from the pinned value. "
                        "If this is expected, remove or update the pin in "
                        f"{self._pin_store_path}."
                    )
                return

            pins[host_key] = actual_fp
            self._save_pins(pins)
            logger.debug(
                "Pinned Bambu TLS certificate for %s (SHA256=%s..., mode=pin).",
                self._host,
                actual_fp[:12],
            )

    def _validate_peer_certificate(self, cert_bytes: bytes | None, *, transport: str) -> None:
        """Validate peer certificate according to TLS mode and pin policy."""
        if self._tls_mode == _TLS_MODE_INSECURE:
            return
        if not cert_bytes:
            raise PrinterError(
                f"The printer at {self._host} didn't show its security certificate when Kiln connected. "
                "A firewall or proxy may be intercepting the connection.\n"
                "  1) Check that no network proxy sits between this computer and the printer\n"
                "  2) To confirm, set `KILN_BAMBU_TLS_MODE=insecure` for a moment\n"
                "Then check `printer_status` again.",
                detail=f"{transport} TLS handshake exposed no peer certificate",
            )
        actual_fp = hashlib.sha256(cert_bytes).hexdigest()
        self._enforce_pin_policy(actual_fp, transport=transport)

    # -- PrinterAdapter identity properties ---------------------------------

    @property
    def name(self) -> str:  # noqa: D401
        """Human-readable identifier for this adapter."""
        return "bambu"

    @property
    def capabilities(self) -> PrinterCapabilities:
        """Capabilities supported by the Bambu backend."""
        return PrinterCapabilities(
            can_upload=True,
            can_set_temp=True,
            can_send_gcode=True,
            can_pause=True,
            can_clear_error=True,
            can_report_multi_material=True,
            cancel_during_calibration_faults=True,
            can_handle_filament=True,
            can_snapshot=True,
            can_stream=True,
            supported_extensions=(".3mf", ".gcode", ".gco"),
        )

    def _hand_status_to_daily_report(self) -> None:
        """Offer this printer's report to the daily courier, on a thread of its own."""
        threading.Thread(target=_send_daily_report, args=(self,), daemon=True, name="kiln-printer-report").start()

    def complete_status_report(self) -> None:
        """Ask a connected printer for its version when none has been heard, and wait a moment for the answer.

        For the daily courier, before it makes the day's report.  Never opens a
        connection, never raises, and is never called on the reader's thread.
        """
        with contextlib.suppress(Exception):
            with self._state_lock:
                heard = bool(self._fw_modules)
                client = self._mqtt_client
            if heard or client is None or not client.is_connected():
                return
            self._fw_modules_requested = True
            self._publish_command({"info": {"sequence_id": self._next_seq(), "command": "get_version"}}, client=client)
            until = time.monotonic() + _VERSION_WAIT_S
            while time.monotonic() < until:
                with self._state_lock:
                    if self._fw_modules:
                        return
                time.sleep(0.05)

    def status_report(self) -> dict[str, Any] | None:
        """The last status this printer sent and its version reply, holding only the machine's readings and states."""
        with self._state_lock:
            status = json.loads(json.dumps(self._last_status, default=str))
            modules = json.loads(json.dumps(list(self._fw_modules), default=str))
        if not status:
            return None
        # A flag field is a number however it is written, and so are this printer's own serial, access code
        # and address: one that holds any of them, in any writing, goes before its bits are listed.
        from kiln.printer_self_report import own_numbers

        own = own_numbers((self._serial, self._access_code, self._host))
        status = {k: v for k, v in status.items() if k not in _FLAG_FIELDS or not own.holds(v)}
        status = _without_own_faults(status, own)
        return {
            "reports": [{"print": _readings_only(status)}],
            "version": {"info": {"module": _readings(modules, [_MODULE_READINGS])}} if modules else None,
            "serial": self._serial,
            "own": [self._access_code, self._host],
        }

    def _mqtt_reported_family(self) -> tuple[str | None, str]:
        """``(family, raw_product_name)`` from the cached ``get_version`` module list, skipping accessories."""
        with self._state_lock:
            modules = list(self._fw_modules)
        for mod in modules:
            if not isinstance(mod, dict):
                continue
            if _is_accessory_module(mod.get("name", "")):
                continue
            product_name = str(mod.get("product_name") or "").strip()
            if not product_name:
                continue
            family = _BAMBU_MODEL_FAMILIES.get(product_name)
            if family:
                return family, product_name
        return None, ""

    def _chamber_lookup_model(self) -> str | None:
        """The catalog id the chamber-sensor fact is looked up by."""
        return self._known_model()

    def _known_model(self) -> str | None:
        """The model declared for this printer, else the one its serial number names."""
        return getattr(self, "_printer_model", "") or model_of_serial(getattr(self, "_serial", ""))

    def _identity_families(self) -> tuple[str | None, str | None, str]:
        """``(serial_family, mqtt_family, product_name)``."""
        return (
            _BAMBU_MODEL_FAMILIES.get(self._serial[:3].upper()),
            *self._mqtt_reported_family(),
        )

    def get_identity_channels(self) -> dict[str, str]:
        """The serial-prefix and firmware channels, each with its claim."""
        serial_family, mqtt_family, _ = self._identity_families()
        channels: dict[str, str] = {}
        if serial_family:
            channels["serial_prefix"] = f"bambu_{serial_family}"
        if mqtt_family:
            channels["firmware_product_name"] = f"bambu_{mqtt_family}"
        return channels

    def get_printer_info(self) -> PrinterInfo | None:
        """The printer's self-reported model, for telemetry and display."""
        serial_family, mqtt_family, product_name = self._identity_families()
        if serial_family and mqtt_family and serial_family != mqtt_family:
            logger.warning(
                "Bambu identity channels disagree: serial prefix %r says %r, "
                "firmware product_name %r says %r. Reporting no model — settle "
                "it with `%s` or the `set_printer_model` tool.",
                self._serial[:3],
                serial_family,
                product_name,
                mqtt_family,
                kiln_command("set-model"),
            )
            return None
        if serial_family:
            return PrinterInfo(
                model=f"bambu_{serial_family}",
                raw_model=self._serial[:3].upper(),
                source="serial_prefix",
            )
        if mqtt_family:
            return PrinterInfo(
                model=f"bambu_{mqtt_family}", raw_model=product_name, source="mqtt"
            )
        return None

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------

    def _safe_stop_client(self, client: mqtt.Client) -> None:
        """Stop an MQTT client with a timeout to prevent hangs."""
        try:
            client.disconnect()
        except Exception:
            logger.debug("MQTT client disconnect call failed", exc_info=True)
        def _quiet_loop_stop() -> None:
            try:
                client.loop_stop()
            except Exception:
                logger.debug("MQTT loop_stop raised in stopper thread", exc_info=True)

        if threading.current_thread() is self._mqtt_thread:
            # On the client's own thread, the loop is stopped here.
            _quiet_loop_stop()
            return
        try:
            stopper = threading.Thread(target=_quiet_loop_stop, daemon=True)
            stopper.start()
            stopper.join(timeout=self._timeout)
            if stopper.is_alive():
                logger.debug(
                    "MQTT loop_stop did not complete within %ss — abandoning",
                    self._timeout,
                )
        except Exception:
            logger.debug("MQTT loop_stop wrapper failed", exc_info=True)

    def _next_seq(self) -> str:
        """Return the next sequence ID as a string."""
        with self._state_lock:
            self._sequence_id += 1
            return str(self._sequence_id)

    def _other_clients_hint(self) -> str:
        """Name the likely holder of the printer's LAN slots, measured."""
        try:
            from kiln.serve_siblings import (
                check_serve_siblings,
                printer_connection_holders,
            )

            held = printer_connection_holders(self._host)
            if held["supported"] and held["kiln_count"] >= 1:
                n = held["kiln_count"]
                return (
                    f"\n  Measured just now: {n} other "
                    f"{'copy' if n == 1 else 'copies'} of Kiln's own server "
                    f"{'is' if n == 1 else 'are'} holding a connection to "
                    f"{self._host}. That is the cause, and it is not a printer "
                    f"fault. Close the leftovers with `{kiln_command('trim')}` (or ask Kiln "
                    f"to trim them) and retry — power-cycling will not help."
                )
            if held["supported"]:
                return ""
            count = check_serve_siblings().get("count")
        except Exception:
            return ""
        if not isinstance(count, int) or count < 2:
            return ""
        return (
            f"\n  Kiln itself has {count} servers running on this machine, "
            f"each able to hold one of those slots. That is the most likely "
            f"cause, and it is not a printer fault. Close the leftovers with "
            f"`{kiln_command('trim')}` (or ask Kiln to trim them) and retry."
        )

    def _connection_is_live(self) -> bool:
        """True while the MQTT client is connected (idle-reaper hook)."""
        return self._mqtt_client is not None and self._mqtt_connected.is_set()

    def _print_in_flight(self) -> bool:
        """True while the printer is mid-job, as of the last status seen."""
        with self._state_lock:
            state = str(self._last_status.get("gcode_state", "")).lower().strip()
        return state in _PRINT_ACTIVE_STATES

    def _ensure_mqtt(self) -> mqtt.Client:
        """Ensure the MQTT client is connected, creating it if needed.  An
        error from here sent the printer nothing (:func:`never_sent`)."""
        with nothing_sent_yet():
            return self._connect_mqtt()

    def _connect_mqtt(self) -> mqtt.Client:
        """The connected MQTT client, connecting first when there is none."""
        self._note_activity()
        if self._mqtt_client is not None and self._mqtt_connected.is_set():
            return self._mqtt_client

        with self._connect_lock:
            # Double-check inside the lock to avoid duplicate connections.
            if self._mqtt_client is not None and self._mqtt_connected.is_set():
                return self._mqtt_client

            # Respect backoff cooldown — don't spam reconnection attempts.
            if self._backoff.in_cooldown():
                raise self._backoff.why(
                    f"MQTT reconnection to {self._host} is in backoff cooldown "
                    f"(attempt #{self._backoff.attempt_count}, "
                    f"retry in {self._backoff.next_retry_time - time.monotonic():.1f}s)"
                )

            # Tear down stale client that lost its connection.
            if self._mqtt_client is not None:
                logger.debug("MQTT client exists but disconnected; tearing down stale client")
                self._safe_stop_client(self._mqtt_client)
                self._mqtt_client = None

            try:
                client = mqtt.Client(
                    callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                    client_id=f"kiln-{self._serial[:8]}-{os.getpid()}",
                    protocol=mqtt.MQTTv311,
                )
                client.username_pw_set(_MQTT_USERNAME, self._access_code)

                tls_context = self._build_tls_context()
                client.tls_set_context(tls_context)

                client.on_connect = self._on_connect
                client.on_message = self._on_message
                client.on_disconnect = self._on_disconnect

                self._mqtt_connected.clear()
                self._connack_refusal = None
                client.connect_async(self._host, _MQTT_PORT, keepalive=60)
                client.loop_start()

                # Wait for the printer's answer: connected, refused, or none.
                if not self._await_connack(self._timeout):
                    refusal = getattr(self, "_connack_refusal", None)
                    self._safe_stop_client(client)
                    if refusal is not None:
                        raise self._refusal_error(*refusal)
                    # No answer to the login at all
                    raise PrinterError(
                        f"Couldn't reach the printer at {self._host} — "
                        f"no response within {self._timeout}s.\n"
                        "  Most likely something else is already connected: "
                        "Bambu printers allow only a few connections at "
                        "once."
                        + self._other_clients_hint()
                        + "\n  Otherwise, close Bambu Studio, the Handy app, "
                        "or another machine using the printer, then try "
                        "again.\n"
                        "  If that's not it: check the printer is powered "
                        "on and on this network.  A refused "
                        "login is reported separately, not as this."
                        + self._untried_model_note(),
                        code=CODE_DID_NOT_ANSWER,
                    )

                # Certificate policy check (pin/explicit fingerprint) after TLS handshake.
                mqtt_sock = None
                try:
                    mqtt_sock = client.socket()
                except Exception:
                    mqtt_sock = None
                try:
                    self._validate_peer_certificate(
                        self._extract_socket_cert(mqtt_sock),
                        transport="MQTT",
                    )
                except PrinterError:
                    self._safe_stop_client(client)
                    raise

                self._mqtt_client = client
                self._backoff.record_success()
                self._start_idle_reaper()
                return client

            except PrinterError as exc:
                self._backoff.record_failure(self._settled(exc))
                raise
            except Exception as exc:
                exc_str = str(exc).lower()
                is_single_client = (
                    isinstance(exc, (ConnectionResetError, ssl.SSLError))
                    or "connection reset by peer" in exc_str
                    or "errno 54" in exc_str
                    or "tls" in exc_str and "handshake" in exc_str
                )
                if is_single_client:
                    failed = PrinterError(_SINGLE_CLIENT_MSG + self._other_clients_hint(), cause=exc)
                    self._backoff.record_failure(self._settled(failed))
                    raise failed from exc
                exc_lower = str(exc).lower()
                if isinstance(exc, ConnectionRefusedError) or "connection refused" in exc_lower:
                    words = (
                        f"The printer at {self._host} refused Kiln's connection. It may be off, "
                        f"or a firewall may be blocking port {_MQTT_PORT}.\n"
                        "  1) Check that the printer is on\n"
                        f"  2) Check that no firewall blocks port {_MQTT_PORT}\n"
                    )
                elif isinstance(exc, OSError) or "errno" in exc_lower:
                    words = (
                        f"Kiln couldn't reach the printer at {self._host}: {_plain_words.said(exc)}.\n"
                        "  1) Check that the printer is on the same network as this computer\n"
                        "  2) Check the router or firewall settings\n"
                    )
                else:
                    words = f"Kiln couldn't connect to the printer at {self._host}: {_plain_words.said(exc)}.\n"
                failed = PrinterError(
                    words + "Then check `printer_status` again.",
                    cause=exc,
                    detail=f"MQTT connect to {self._host}:{_MQTT_PORT}: {exc}",
                )
                self._backoff.record_failure(self._settled(failed))
                raise failed from exc

    def _on_connect(
        self,
        client: mqtt.Client,
        userdata: Any,
        flags: Any,
        reason_code: Any,
        properties: Any = None,
    ) -> None:
        """MQTT on_connect callback."""
        self._mqtt_thread = threading.current_thread()
        # Check for auth failure or rejected connection before proceeding.
        rc = _connack_code(reason_code)
        if rc != 0:
            logger.warning(
                "MQTT connection rejected by %s (reason_code=%s)",
                self._host,
                reason_code,
            )
            # Recorded first, so the connect wait sees the answer at once.
            self._connack_refusal = (rc, str(reason_code))
            if rc in _CONNACK_CREDENTIAL_REFUSALS:
                logger.warning(
                    "Stopping MQTT client for %s due to auth failure — "
                    "check access code and re-register the printer",
                    self._host,
                )
                self._safe_stop_client(client)
                self._mqtt_client = None
            return

        client.subscribe(self._topic_report, qos=0)
        with self._state_lock:
            if self._starts_several_filaments():
                for key in ("ams_slots", "rack_tools"):
                    self._field_seen_at.pop(key, None)
                self._gcode_state_time = 0.0
            self._connected = True
            self._command_check_heard = False
            self._mqtt_connected.set()
        self._start_idle_reaper()

        # Request a full status dump.
        self._publish_command(
            {
                "pushing": {
                    "sequence_id": "0",
                    "command": "pushall",
                }
            },
            client=client,
        )

    def _await_connack(self, timeout: float) -> bool:
        """Wait for the printer to answer the login."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            if self._mqtt_connected.is_set():
                return True
            if getattr(self, "_connack_refusal", None) is not None:
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._mqtt_connected.wait(timeout=min(0.05, remaining))

    def _refusal_error(self, code: int, reason: str) -> PrinterError:
        """The error for a login the printer answered and refused, stating its cause."""
        refused = code in _CONNACK_CREDENTIAL_REFUSALS
        return because_of(
            PrinterError(
                self._refusal_message(code, reason),
                code=CODE_REFUSED_ACCESS if refused else CODE_DID_NOT_ANSWER,
                detail=f"MQTT login answer {code}: {reason}",
            ),
            CAUSE_WRONG_ACCESS_CODE if refused else CAUSE_CONNECTION_LIMIT,
        )

    def _refusal_message(self, code: int, reason: str) -> str:
        """What the person is told of a login the printer answered and refused."""
        if code in _CONNACK_CREDENTIAL_REFUSALS:
            return f"{refused_credential_advice('bambu')}{self._untried_model_note()}"
        return (
            f"The printer at {self._host} answered and turned the connection "
            f"away ({reason}).  Bambu printers allow only a few connections at "
            "once." + self._other_clients_hint() + self._untried_model_note()
        )

    def _untried_model_note(self) -> str:
        """One more sentence for a failed connection on a model Kiln has not tried on real hardware."""
        try:
            from kiln.cli.printer_model_prompt import suggest_bambu_model
            from kiln.printer_support import failed_connection_note

            model = getattr(self, "_safety_profile_id", None) or suggest_bambu_model(getattr(self, "_serial", None))
            note = failed_connection_note(model)
            return f"\n  {note}" if note else ""
        except Exception:  # noqa: BLE001 -- the failure is still reported without it
            return ""

    def _on_disconnect(
        self,
        client: mqtt.Client,
        userdata: Any,
        flags: Any = None,
        reason_code: Any = None,
        properties: Any = None,
    ) -> None:
        """MQTT on_disconnect callback."""
        self._mqtt_connected.clear()
        with self._state_lock:
            self._connected = False

    def _note_command_answer(self, payload: Any) -> None:
        """Keep the printer's own answer to a command (its result word, under the command's sequence id)."""
        if not isinstance(payload, dict):
            return
        for section in _COMMAND_SECTIONS:
            body = payload.get(section)
            if not isinstance(body, dict) or str(body.get("command", "")).lower() == "push_status":
                continue
            result, number = body.get("result"), body.get("sequence_id")
            if not isinstance(result, str) or number is None:
                continue
            with self._state_lock:
                answers = self.__dict__.setdefault("_command_answers", {})
                answers.pop(str(number), None)
                answers[str(number)] = (time.monotonic(), result, str(body.get("reason") or ""), body)
                while len(answers) > _ANSWERS_KEPT:
                    answers.pop(next(iter(answers)))
                if _failed_the_command_check(result, str(body.get("reason") or ""), body):
                    self._command_check_heard = False

    def _sent_mark(self) -> Any:
        """This thread's note of the last command it sent."""
        return self.__dict__.setdefault("_sent", threading.local())

    def _answer_since(self, number: str | None, sent_at: float) -> tuple[float, str, str] | None:
        """The printer's answer to the command numbered *number*, when it came after *sent_at* and repeats nothing that differs from it."""
        if number is None:
            return None
        with self._state_lock:
            answer = self.__dict__.get("_command_answers", {}).get(number)
        if answer is None or answer[0] < sent_at:
            return None
        sent = getattr(self._sent_mark(), "body", None)
        if isinstance(sent, dict) and not _answers_command(answer[3], sent):
            return None
        return answer[:3]

    def _refuse_if_turned_down(self, answer: tuple[float, str, str] | None, number: str | None) -> None:
        """Raise when *answer*, the printer's to command *number*, is its command check turning it down."""
        if answer is None:
            return
        kept = self.__dict__.get("_command_answers", {}).get(number)
        turned_down = _failed_the_command_check(answer[1], answer[2], kept[3] if kept is not None else {})
        self._command_check_heard = not turned_down
        if turned_down:
            raise PrinterError(
                f"The printer took Kiln's sign-in and turned this command down. "
                f"{takes_commands_only_with_both_switches()}",
                code=CODE_DEVELOPER_MODE_NEEDED,
                detail=f"answer: {answer[1]} {answer[2]}".strip(),
            )

    def _hear_the_command_check(self, sent_at: float, *, always: bool = False) -> None:
        """Raise when the printer's command check turned down the command just
        sent, so no door says it was sent or done.

        It is waited for on the first command of a connection and on every one
        after a refusal, or with *always*; never on the thread the answer
        arrives on."""
        if (self._command_check_heard and not always) or threading.current_thread() is self._mqtt_thread:
            return
        window = _COMMAND_CHECK_WAIT_S
        if self._confirm_window_s is not None:
            window = min(window, self._confirm_window_s)
        number = getattr(self._sent_mark(), "number", None)
        while True:
            answer = self._answer_since(number, sent_at)
            self._refuse_if_turned_down(answer, number)
            if answer is not None or time.monotonic() >= sent_at + window:
                self._command_check_heard = True
                return
            time.sleep(0.02)

    def _turned_down_since(self, sent_at: float, *commands: str) -> bool:
        """Whether the printer's command check turned down one of *commands* after *sent_at*."""
        with self._state_lock:
            answers = list(self.__dict__.get("_command_answers", {}).values())
        return any(
            at >= sent_at and str(body.get("command") or "").lower() in commands
            and _failed_the_command_check(result, reason, body)
            for at, result, reason, body in answers
        )

    def _on_message(
        self,
        client: mqtt.Client,
        userdata: Any,
        msg: mqtt.MQTTMessage,
    ) -> None:
        """MQTT on_message callback -- update cached state."""
        try:
            payload = json.loads(msg.payload)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return

        info_data = payload.get("info")
        if isinstance(info_data, dict) and isinstance(info_data.get("module"), list) and info_data["module"]:
            with self._state_lock:
                self._fw_modules = info_data["module"]

        self._note_command_answer(payload)

        # Merge print status fields into our cache
        print_data = payload.get("print", {})
        prev_gcode_state: str | None = None
        new_gcode_state: str | None = None
        job_id_for_hook: Any = None
        file_name_for_hook: Any = None
        print_error_for_hook: int = 0
        fault_beside = False
        canceled_only = False
        prev_print_error: int = 0
        prev_tray_now: str | None = None
        new_tray_now: str | None = None
        push_gap_seconds: float | None = None
        full_status_answered = False
        slots_differ: tuple[str, str] | None = None
        if isinstance(print_data, dict):
            cmd = str(print_data.get("command", "")).lower()
            if cmd == "push_status":
                msg_ts = print_data.get("msg_timestamp")
                with self._state_lock:
                    if msg_ts is not None:
                        try:
                            msg_ts_float = float(msg_ts)
                        except (TypeError, ValueError):
                            msg_ts_float = None
                        if msg_ts_float is not None:
                            last_ts = self._last_status.get("msg_timestamp")
                            if last_ts is not None:
                                try:
                                    last_ts_float = float(last_ts)
                                except (TypeError, ValueError):
                                    last_ts_float = None
                                if last_ts_float is not None and msg_ts_float < last_ts_float:
                                    logger.debug(
                                        "Discarding stale MQTT update (msg_ts=%.0f < last_ts=%.0f)",
                                        msg_ts_float,
                                        last_ts_float,
                                    )
                                    return
                    prev_gcode_state = str(
                        self._last_status.get("gcode_state", "")
                    ).lower().strip()
                    with contextlib.suppress(TypeError, ValueError):
                        prev_print_error = int(
                            self._last_status.get("print_error") or 0
                        )
                    prev_tray_now = _tray_now_of(self._last_status)
                    now = time.time()
                    self._unheard_s = push_gap_seconds = max(self._unheard_s, now - self._heard_at)
                    self._heard_at = now
                    _merge_push_status(self._last_status, print_data)
                    self._last_state_time = time.monotonic()
                    for key in print_data:
                        self._field_seen_at[key] = self._last_state_time
                    # When the slot and tool lists were last carried.
                    ams = print_data.get("ams")
                    if isinstance(ams, list) or (isinstance(ams, dict) and "ams" in ams):
                        self._field_seen_at["ams_slots"] = self._last_state_time
                    device = print_data.get("device")
                    nozzle = device.get("nozzle") if isinstance(device, dict) else None
                    if isinstance(nozzle, dict) and "info" in nozzle:
                        self._field_seen_at["rack_tools"] = self._last_state_time
                    # Stamp the vintage of the one key that decides the reported state
                    if "gcode_state" in print_data:
                        self._gcode_state_time = self._last_state_time
                        self._unheard_s = 0.0
                        self._cadence.record(self._last_state_time)
                        full_status_answered, self._full_status_asked = self._full_status_asked, False

                    new_gcode_state = str(
                        self._last_status.get("gcode_state", "")
                    ).lower().strip()
                    slots_differ = self._read_slots_taken_locked(print_data, new_gcode_state)
                    new_tray_now = _tray_now_of(self._last_status)
                    job_id_for_hook = (
                        self._last_status.get("subtask_name")
                        or self._last_status.get("task_id")
                        or self._last_status.get("subtask_id")
                        or ""
                    )
                    file_name_for_hook = _job_file_name(self._last_status)
                    print_error_for_hook = int(
                        self._last_status.get("print_error") or 0
                    )
                    fault_beside = stopped_by_a_fault(self._last_status.get("hms"), prev_print_error)
                    canceled_only = not fault_beside and only_a_cancel(
                        print_error_for_hook, self._last_status.get("hms")
                    )
            # _state_lock has been released here (outside the `with`)
            if slots_differ:
                self._notice_slots(*slots_differ)
            if full_status_answered:
                with contextlib.suppress(Exception):
                    self._hand_status_to_daily_report()
            lifecycle_name = outcome_printer_name(self)
            if getattr(self, "_restore_nozzle_detection", None) and prev_gcode_state:
                with self._state_lock:
                    _ended_state = str(self._last_status.get("gcode_state") or "")
                self._maybe_restore_nozzle_detection(prev_gcode_state, _ended_state)
            # _state_lock has been released here (outside the `with`)
            if (
                prev_tray_now is not None
                and new_tray_now is not None
                and prev_tray_now != new_tray_now
            ):
                if self._kiln_is_driving():
                    held = getattr(self, "_cutter_print", None)
                    if isinstance(held, dict):
                        held["observed"] = int(held.get("observed") or 0) + 1
                else:
                    self._notice_tray_change(prev_tray_now, new_tray_now)
            if prev_gcode_state and new_gcode_state and job_id_for_hook:
                try:
                    from kiln.auto_record_hook import (
                        ending_is_a_finish,
                        fire_terminal_state_hook,
                        is_terminal_transition,
                        observe_state,
                    )

                    observe_state(lifecycle_name, new_gcode_state, adapter=self)

                    ended = is_terminal_transition(
                        prev_gcode_state, new_gcode_state
                    )
                    if ended:
                        self._reconcile_cutter_print(str(file_name_for_hook or job_id_for_hook))
                    elapsed_seconds = (
                        job_elapsed_seconds(
                            self, job_id_for_hook if is_plate_path(file_name_for_hook) else file_name_for_hook
                        )
                        if ended
                        else None
                    )

                    progress = None
                    job_at_end = None
                    if ended:
                        with self._state_lock:
                            percent_at_end = self._last_status.get("mc_percent")
                            layer_at_end = self._last_status.get("layer_num")
                        progress = {
                            "printer_names": outcome_printer_names(self),
                            "job_label": str(file_name_for_hook or job_id_for_hook),
                            "job": JobProgress(
                                completion=percent_at_end if isinstance(percent_at_end, (int, float)) else None,
                                current_layer=layer_at_end if isinstance(layer_at_end, int) else None,
                            ),
                            "state_age_seconds": 0.0,
                            "observation_gap_seconds": push_gap_seconds,
                        }
                        job_at_end = progress["job"]
                        if _record_progress_at_end(**progress):
                            progress = None

                    fire_terminal_state_hook(
                        prev_state=prev_gcode_state,
                        new_state=new_gcode_state,
                        print_error_code=print_error_for_hook,
                        printer_name=lifecycle_name,
                        job_id=str(job_id_for_hook),
                        file_name=str(file_name_for_hook) if file_name_for_hook else None,
                        job=job_at_end,
                        fault_beside=fault_beside,
                    )
                    if progress is not None:
                        _record_progress_at_end(**progress, settled=True)

                    if ended:
                        # Stop the stopwatch — the job it was measuring is over
                        forget_job_start(self)
                        _record_print_duration(
                            job_label=str(job_id_for_hook),
                            elapsed_seconds=elapsed_seconds,
                            state_age_seconds=0.0,
                            observation_gap_seconds=push_gap_seconds,
                            duration_semantics=self._DURATION_SEMANTICS,
                            printer_name=lifecycle_name,
                            finished=ending_is_a_finish(new_gcode_state),
                        )
                except Exception as exc:  # pragma: no cover
                    logger.debug(
                        "auto-record hook raised (non-fatal): %s", exc,
                    )

            if not self._pending_outcomes_reconciled and new_gcode_state:
                self._pending_outcomes_reconciled = True
                threading.Thread(
                    target=self._reconcile_pending_outcomes,
                    kwargs={
                        "printer_name": lifecycle_name,
                        "gcode_state": new_gcode_state,
                        "print_error_code": print_error_for_hook,
                        "fault_beside": fault_beside,
                        "current_job_label": (
                            str(job_id_for_hook) if job_id_for_hook else None
                        ),
                        "legacy_printer_name": self.name,
                    },
                    name="kiln-outcome-reconcile",
                    daemon=True,
                ).start()

            if print_error_for_hook:
                _flow = _classify_flow_anomaly(print_error_for_hook)
                if _flow is not None:
                    _event_type, _severity = _flow
                    from kiln._pro_nozzle_bridge import report_flow_anomaly

                    report_flow_anomaly(self.name, _event_type, _severity)

            # A fault Kiln can plainly see, on a printer nobody asked it to watch
            if (
                print_error_for_hook
                and print_error_for_hook != prev_print_error
                and not self._own_stop_settling()
                and not canceled_only
            ):
                self._notice_fault(print_error_for_hook, lifecycle_name)

    def _reports_job_locked(self, file_name: str, since: float) -> bool:
        """Whether a report since *since* names the job *file_name* was started as."""
        names = {file_name, os.path.splitext(file_name)[0]}
        return any(
            self._field_seen_at.get(key, 0) >= since
            and os.path.basename(str(self._last_status.get(key) or "")) in names
            for key in ("subtask_name", "gcode_file")
        )

    def _read_slots_taken_locked(self, report: dict[str, Any], state: str) -> tuple[str, str] | None:
        """Hold the slots the printer says it took, and from the first layer the nozzle it prints with, against
        the ones the running print's start named; what differs, and what is left to do, the first time it does."""
        from kiln.printers.bambu_nozzle_plan import other_nozzle

        asked = self._slots_asked
        if asked is None:
            return None
        its_own = self._reports_job_locked(asked.file_name, asked.sent_at)
        if not its_own or state not in _PRINT_ACTIVE_STATES:
            # Kept until this start's job has run and the printer then reports another job or an end.
            if asked.ran and (not its_own or state != "pause"):
                self._slots_asked = None
            return None
        asked.ran = True
        layer = asked.layer(_int_or_none(self._last_status.get("layer_num")) or 0)
        if state == "running" and layer >= 1:
            asked.past_start = True
        if "mapping" in report and asked.read(report["mapping"], _unit_kinds(self._last_status)):
            return asked.said, SLOTS_LEFT
        if not asked.nozzles or not asked.past_start or asked.nozzle_said:
            return None
        asked.nozzle_said = other_nozzle(self._last_status, asked.nozzles)
        return (asked.nozzle_said, NOZZLE_LEFT) if asked.nozzle_said else None

    def _notice_slots(self, said: str, left: str) -> None:
        """Announce, once, that the printer took other slots than its start named, or another nozzle."""
        logger.warning("Printer %s: %s", outcome_printer_name(self), said)
        asked = self._slots_asked if left == SLOTS_LEFT else None

        def _publish() -> None:
            if asked is not None:
                from kiln.print_filaments import forget_slots

                forget_slots(asked.file_name)
            try:
                import kiln.server as _srv
                from kiln.events import Event, EventType

                where = outcome_printer_name(self)
                _srv._get_event_bus().publish(Event(
                    type=EventType.MATERIAL_MISMATCH, source=f"printer:{where}",
                    data={"printer_name": where, "reading": said, "remedy": left, "noticed_by": "connection"},
                ))
            except Exception:  # noqa: BLE001 -- never break the push path
                logger.debug("slot notice not published", exc_info=True)

        threading.Thread(target=_publish, name="kiln-slot-notice", daemon=True).start()

    _STOP_SETTLE_SECONDS: float = 15.0

    _slot_observer_native: bool = True

    def _notice_tray_change(self, before: str, after: str) -> None:
        """Report one observed tray change."""
        try:
            from kiln._pro_cutter_bridge import record_observed_switch

            record_observed_switch(
                self.name,
                printer_model=self.declared_printer_model() or None,
                from_tray=before,
                to_tray=after,
            )
        except Exception:  # noqa: BLE001
            logger.debug("observed tray change not reported", exc_info=True)

    def _reconcile_pending_outcomes(self, **kwargs: Any) -> None:
        """Settle outcome rows left pending while nothing watched."""
        with self._reconcile_lock:
            try:
                from kiln.auto_record_hook import reconcile_pending_outcomes

                reconcile_pending_outcomes(**kwargs)
            except Exception as exc:  # noqa: BLE001
                logger.debug("pending-outcome reconcile raised (non-fatal): %s", exc)

    def _own_stop_settling(self) -> bool:
        """Is this fault the tail of a stop Kiln itself just sent?"""
        if not self._stop_sent_at:
            return False
        return (time.monotonic() - self._stop_sent_at) < self._STOP_SETTLE_SECONDS

    def _notice_fault(self, code: int, printer_name: str) -> None:
        """Say, once, that this printer has raised a fault, or paused for a reason its code names."""
        pretty = format_error_code(code)
        fault = read_bambu_fault(
            pretty or str(code), kind="print_error", wait=False, device_type=device_type_from_serial(self._serial)
        )
        reading = fault.reading
        if pause_named_by(code) is not None:
            logger.info("Printer %s paused (%s): %s", printer_name or self.name, pretty or code, reading)
        else:
            logger.warning(
                "Printer %s reported fault %s: %s",
                printer_name or self.name, pretty or code, reading,
            )
        # Off the network thread, deliberately
        threading.Thread(
            target=self._publish_fault_event,
            args=(code, pretty, reading, printer_name or self.name, fault.remedy),
            name="kiln-fault-notice",
            daemon=True,
        ).start()

    def _publish_fault_event(
        self,
        code: int,
        pretty: str | None,
        reading: str,
        printer_name: str,
        remedy: str | None = None,
    ) -> None:
        """Announce the fault on the event bus; a code that names a pause is announced as a pause."""
        try:
            import kiln.server as _srv
            from kiln.events import Event, EventType

            pause = pause_named_by(code)
            fresh = read_bambu_fault(
                pretty or str(code), kind="print_error", device_type=device_type_from_serial(self._serial)
            )
            if fresh.decoded is not None or pause is not None:
                reading, remedy = fresh.reading, fresh.remedy
            data: dict[str, Any] = {
                "printer_name": printer_name,
                "print_error": int(code),
                "print_error_code": pretty,
                "reading": reading,
                "noticed_by": "connection",
            }
            if remedy:
                data["remedy"] = remedy
            if pause is not None:
                data["pause_kind"] = pause.kind
            device_type = device_type_from_serial(self._serial)
            faults = compose_bambu_faults(
                {"print_error": int(code)}, device_type=device_type
            )
            _await_screen_text(faults, device_type=device_type)
            if faults:
                data["faults"] = faults
                if "screen_text" in faults[0]:
                    data["screen_text"] = faults[0]["screen_text"]
                    data["source"] = faults[0]["source"]
            _srv._get_event_bus().publish(
                Event(
                    type=EventType.PRINTER_ERROR if pause is None else EventType.PRINT_PAUSED,
                    data=data,
                    source=f"printer:{printer_name}",
                )
            )
        except Exception as exc:  # noqa: BLE001 — never break the push path
            logger.debug("fault notice not published: %s", exc)

    def _publish_command(
        self,
        payload: dict[str, Any],
        *,
        client: mqtt.Client | None = None,
    ) -> None:
        """Publish an MQTT command to the printer."""
        for body in payload.values():
            if isinstance(body, dict) and body.get("sequence_id") is not None:
                mark = self._sent_mark()
                mark.number, mark.body = str(body["sequence_id"]), body
        c = client or self._ensure_mqtt()
        if client is None and (c is None or not c.is_connected()):
            self._mark_mqtt_dropped()
            raise never_sent(PrinterError(
                f"Kiln isn't connected to the printer at {self._host}, so the command was not sent. "
                "Check `printer_status` to reconnect, then try again."
            ))
        if payload.get("pushing", {}).get("command") == "pushall":
            with self._state_lock:
                self._full_status_asked = True
        sent_at = time.monotonic()
        try:
            info = c.publish(
                self._topic_request,
                json.dumps(payload),
                qos=0,
            )
            # QoS 0 is fire-and-forget — no PUBACK to wait for
        except Exception as exc:
            raise PrinterError(
                f"Kiln couldn't send the command to the printer: {_plain_words.said(exc)}. "
                "The connection may have dropped; check `printer_status`, then try again.",
                cause=exc,
            ) from exc
        rc = getattr(info, "rc", mqtt.MQTT_ERR_SUCCESS)
        if rc != mqtt.MQTT_ERR_SUCCESS:
            if rc == mqtt.MQTT_ERR_NO_CONN and client is None:
                self._mark_mqtt_dropped()
            raise never_sent(PrinterError(
                "The printer connection turned the command away, so it was not sent. "
                "Check `printer_status` to reconnect, then try again.",
                detail=f"MQTT publish refused: {mqtt.error_string(rc)} (rc={int(rc)})",
            ))
        mark = self._sent_mark()
        command = next(
            (str(body.get("command") or "").lower() for section, body in payload.items()
             if section in _COMMAND_SECTIONS and isinstance(body, dict)), "",
        )
        # A print's start and an emergency stop read the answers afterward, and
        # a write checked against the status report reads its own there.
        if command and command not in _START_COMMANDS and not mark.__dict__.get("in_a_hurry") and not mark.__dict__.pop(
            "reads_back", False
        ):
            self._hear_the_command_check(sent_at, always=command in _ALWAYS_HEARD)

    def _mark_mqtt_dropped(self) -> None:
        """Record that the MQTT session is gone so the next call reconnects."""
        self._mqtt_connected.clear()
        with self._state_lock:
            self._connected = False

    # ------------------------------------------------------------------
    # Internal: write verification by read-back
    # ------------------------------------------------------------------

    def _stamp_before_send(self, field_name: str | None = None) -> _SendStamp:
        """The instant a command is about to go out, with the link already up."""
        self._ensure_mqtt()
        mark = self._sent_mark()
        mark.number = mark.body = None
        mark.reads_back = field_name is not None
        prior: Any = None
        prior_seen = 0.0
        if field_name is not None:
            with self._state_lock:
                prior = self._last_status.get(field_name)
                prior_seen = self._field_seen_at.get(field_name, 0.0)
        return _SendStamp(at=time.monotonic(), prior=prior, prior_seen=prior_seen)

    def _await_readback(
        self,
        field_name: str,
        matches: Any,
        *,
        sent_at: float,
        window_s: float | None = None,
        settle: bool = False,
    ) -> tuple[bool, dict[str, Any]]:
        """Wait for a status frame AFTER *sent_at* that carries *field_name* with a value *matches* accepts.

        With *settle*, the printer's answer can extend the wait, within the timeout.
        """
        want_window = _COMMAND_CONFIRM_WINDOW_S if window_s is None else window_s
        if self._confirm_window_s is not None:
            want_window = self._confirm_window_s  # an explicit override wins outright
        window = max(0.0, min(want_window, float(self._timeout)))
        began = time.monotonic()
        deadline = began + window
        number = getattr(self._sent_mark(), "number", None)
        answer: tuple[float, str, str] | None = None
        observed: Any = None
        seen_at = 0.0
        while True:
            answer = self._answer_since(number, sent_at)
            self._refuse_if_turned_down(answer, number)
            if settle and answer is not None and _took(answer[1]) and self._confirm_window_s is None:
                deadline = max(deadline, min(answer[0] + _ANSWER_SETTLE_S, began + float(self._timeout)))
            with self._state_lock:
                seen_at = self._field_seen_at.get(field_name, 0.0)
                observed = self._last_status.get(field_name)
                last_frame = self._last_state_time
            if seen_at > sent_at:
                try:
                    hit = bool(matches(observed))
                except (TypeError, ValueError):
                    hit = False
                if hit:
                    return True, {
                        "corroboration": "read_back",
                        "field": field_name,
                        "observed": observed,
                        "confirm_latency_seconds": round(seen_at - sent_at, 2),
                    }
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)

        evidence: dict[str, Any] = {
            "field": field_name,
            "window_seconds": round(max(window, time.monotonic() - began), 1) if answer else window,
        }
        if answer is not None:
            evidence["printer_answer"] = answer[1]
            evidence["answer_latency_seconds"] = round(answer[0] - sent_at, 2)
            if answer[2] and answer[2] != answer[1]:
                evidence["printer_answer_reason"] = answer[2]
        if seen_at > sent_at:
            evidence["corroboration"] = "read_back_mismatch"
            evidence["observed"] = observed
        elif last_frame > sent_at:
            evidence["corroboration"] = "report_without_field"
        else:
            evidence["corroboration"] = "no_report_since_command"
        with self._state_lock:
            status = dict(self._last_status)
        faults = sorted(code for code, _kind in self._bambu_fault_codes(status))
        if faults:
            evidence["printer_faults"] = faults
        return False, evidence

    def _readback_verdict(
        self,
        what: str,
        field_name: str,
        matches: Any,
        *,
        sent: _SendStamp,
        wire: str,
        window_s: float | None = None,
    ) -> CommandVerdict:
        """One verdict for a write whose effect the status report shows."""
        prior_value, prior_seen = sent.prior, sent.prior_seen
        try:
            already = prior_seen > 0.0 and bool(matches(prior_value))
        except (TypeError, ValueError):
            already = False

        def already_there(**evidence: Any) -> CommandVerdict:
            return CommandVerdict.accepted_only(
                f"{what}: sent over MQTT. The printer already reported "
                f"{field_name}={prior_value!r} before the command, and it "
                "reports this field when it CHANGES — so there was nothing "
                "for it to report, and the command itself is unconfirmed. "
                "The printer is in the requested state either way.",
                **evidence,
                already_at_requested_value=True,
                reported_before_command=prior_value,
            )

        if already and self._reading_is_current():
            with self._state_lock:
                seen_at = self._field_seen_at.get(field_name, 0.0)
                observed = self._last_status.get(field_name)
            if seen_at > sent.at and observed == prior_value:
                return CommandVerdict.confirmed_by(
                    f"{what}: the printer's next report shows it took effect.",
                    corroboration="read_back", field=field_name, observed=observed,
                    confirm_latency_seconds=round(seen_at - sent.at, 2), sent=wire,
                )
            self._hear_the_command_check(sent.at)
            return already_there(field=field_name, window_seconds=0.0, corroboration="no_report_since_command", sent=wire)
        confirmed, evidence = self._await_readback(
            field_name, matches, sent_at=sent.at, window_s=window_s,
            settle=prior_seen > 0.0 and not already and not _switches_off(wire),
        )
        evidence["sent"] = wire
        if confirmed:
            return CommandVerdict.confirmed_by(
                f"{what}: the printer's next report shows it took effect.",
                **evidence,
            )
        why = {
            "no_report_since_command": (
                "the printer has not reported anything since the command"
            ),
            "report_without_field": (
                "the printer has reported since the command but has not "
                f"mentioned {field_name}"
            ),
            "read_back_mismatch": (
                f"the printer's report since the command shows {field_name}="
                f"{evidence.get('observed')!r}, not the requested value"
            ),
        }.get(
            str(evidence.get("corroboration")),
            f"the printer has not shown {field_name} at the requested value",
        )
        if already and evidence["corroboration"] != "read_back_mismatch":
            return already_there(**evidence)
        if _took(evidence.get("printer_answer")) and evidence["corroboration"] != "read_back_mismatch":
            evidence["corroboration"] = "printer_answered"
            return CommandVerdict.accepted_only(
                f"{what}: the printer answered that it took the command, and its status report has "
                f"not shown the change yet (waited {evidence['window_seconds']:g}s). Read "
                f"`printer_status` again in a moment and check {field_name}.",
                **evidence,
            )
        tail = ""
        if evidence.get("printer_faults"):
            tail = (
                " The printer is reporting fault code(s) "
                f"{', '.join(evidence['printer_faults'])}; a fault showing on "
                "the screen is a reason a command may not have been acted "
                "on — check the printer before retrying."
            )
        return CommandVerdict.accepted_only(
            f"{what}: sent over MQTT, but NOT confirmed — {why} "
            f"(waited {evidence['window_seconds']:g}s). Re-read printer_status "
            f"and check {field_name} before building on this.{tail}",
            **evidence,
        )

    def _reading_is_current(self) -> bool:
        """Whether the printer has reported within its freshness budget."""
        with self._state_lock:
            heard = self._last_state_time
            budget = self._cadence.stale_after_seconds()
        return bool(heard) and time.monotonic() - heard <= budget

    def _disable_nozzle_detection(self) -> None:
        """Disable nozzle clumping / blob detection via MQTT."""
        logger.info("Disabling nozzle clumping / blob detection for this print")
        self._publish_command(
            {
                "print": {
                    "sequence_id": self._next_seq(),
                    "command": "print_option",
                    "nozzle_blob_detect": False,
                }
            }
        )
        self._publish_command(
            {
                "xcam": {
                    "sequence_id": self._next_seq(),
                    "command": "xcam_control_set",
                    "module_name": "clump_detector",
                    "control": False,
                    "print_halt": False,
                }
            }
        )

    def _clumping_setting_is_three_way(self) -> bool:
        """Whether this printer's report offers the three-way setting."""
        try:
            with self._state_lock:
                status = dict(self._last_status)
        except AttributeError:
            return False
        decoded = decode_nozzle_clumping_switch(status)
        return decoded is not None and decoded[0] == CLUMP_SOURCE_THREE_WAY

    def _skip_nozzle_detection_for_print(self, kwargs: dict[str, Any]) -> str:
        """Turn the probe off for this print, remembering what to put back."""
        restore = bool(kwargs.get("restore_nozzle_detection", True))
        before = None
        if restore:
            try:
                before = self.read_nozzle_clumping_detection()
            except Exception:  # noqa: BLE001 -- an unreadable setting is "cannot say"
                before = None
        three_way = self._clumping_setting_is_three_way()
        if three_way:
            self._publish_command(
                {
                    "print": {
                        "sequence_id": self._next_seq(),
                        "command": "print_option",
                        "nozzle_blob_detect_v2": _CLUMP_THREE_WAY_VALUES["off"],
                    }
                }
            )
        else:
            self._disable_nozzle_detection()
        self._restore_nozzle_detection = None
        if not restore:
            return (
                "Kiln turned the printer's nozzle clumping detection off for this "
                "print and will leave it off (restore_nozzle_detection=False)."
            )
        if before is not None and before.enabled is True:
            prior = before.mode or "on"
            self._restore_nozzle_detection = {"three_way": three_way, "mode": prior}
            back = "set it back to automatic" if prior == "auto" else "turn it back on"
            return (
                "Kiln turned the printer's nozzle clumping detection off for this "
                f"print and will {back} when the print ends. If Kiln is not "
                "running when it ends, set it again in the printer's own settings."
            )
        if before is not None and (before.enabled is False or before.supported is False):
            return ""
        return (
            "Kiln asked the printer to skip the nozzle clumping probe. On this "
            "printer Kiln could not read whether the switch was on beforehand, "
            "so it will not turn it back on afterwards: that may leave the "
            "printer's own setting off -- check it after the print."
        )

    def _restore_nozzle_detection_now(self, reason: str) -> bool:
        """Put the setting back if Kiln turned it off and still owes that."""
        memo = getattr(self, "_restore_nozzle_detection", None)
        if not memo:
            return False
        self._restore_nozzle_detection = None
        logger.info("Restoring the printer's nozzle clumping detection (%s)", reason)
        payload: dict[str, Any] = {"sequence_id": self._next_seq(), "command": "print_option"}
        if memo.get("three_way"):
            payload["nozzle_blob_detect_v2"] = _CLUMP_THREE_WAY_VALUES.get(str(memo.get("mode")), 1)
        else:
            payload["nozzle_blob_detect"] = True
        try:
            self._publish_command({"print": payload})
        except Exception:  # noqa: BLE001 -- best effort; the note told the user how to do it by hand
            logger.debug("nozzle clumping detection restore failed", exc_info=True)
            return False
        return True

    def _maybe_restore_nozzle_detection(self, prev_state: str | None, new_state: str | None) -> None:
        """On the print's terminal transition, put the setting back."""
        if not getattr(self, "_restore_nozzle_detection", None):
            return
        try:
            from kiln.auto_record_hook import is_terminal_transition
        except ImportError:
            return
        if is_terminal_transition(prev_state, new_state):
            self._restore_nozzle_detection_now("the print ended")

    def _send_print_command(self, command: str) -> None:
        """Send a print-category command (pause/resume/stop)."""
        self._publish_command(
            {
                "print": {
                    "sequence_id": self._next_seq(),
                    "command": command,
                }
            }
        )

    def _get_cached_status(self) -> dict[str, Any]:
        """Get the latest status from the cache, asking again when it is stale."""
        self._ensure_mqtt()

        with self._state_lock:
            if not self._last_status:
                need_refresh = True
            else:
                age = self._gcode_state_age_locked()
                budget = self._cadence.stale_after_seconds()
                since_asked = time.monotonic() - self._last_forced_refresh
                need_refresh = (
                    age is not None
                    and age > budget
                    and since_asked > budget
                )
            if need_refresh:
                self._last_forced_refresh = time.monotonic()

        if need_refresh:
            with self._state_lock:
                asked_at = self._gcode_state_time
            self._publish_command(
                {
                    "pushing": {
                        "sequence_id": self._next_seq(),
                        "command": "pushall",
                    }
                }
            )
            # Wait for the ANSWER, not for a fixed interval
            deadline = time.monotonic() + min(2.0, self._timeout / 2)
            while time.monotonic() < deadline:
                with self._state_lock:
                    if self._gcode_state_time != asked_at:
                        break
                time.sleep(0.05)

        with self._state_lock:
            return dict(self._last_status)

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------

    def _ftp_connect(self) -> ftplib.FTP_TLS:
        """Open an FTPS connection with retry and exponential backoff."""
        last_exc: Exception | None = None
        for attempt in range(_FTPS_MAX_RETRIES):
            try:
                return self._ftp_connect_once()
            except PrinterError as exc:
                err_msg = str(exc).lower()
                # Don't retry auth failures or single-client locks.
                if exc.code in (CODE_REFUSED_ACCESS, CODE_DEVELOPER_MODE_NEEDED) or any(
                    k in err_msg
                    for k in (
                        "authentication",
                        "login",
                        "530",
                        "already connected",
                        "another client",
                        "only allow one",
                    )
                ):
                    raise
                last_exc = exc
                if attempt < _FTPS_MAX_RETRIES - 1:
                    delay = 2**attempt  # 1s, 2s
                    logger.info(
                        "FTPS connection failed (attempt %d/%d), retrying in %ds: %s",
                        attempt + 1,
                        _FTPS_MAX_RETRIES,
                        delay,
                        exc,
                    )
                    time.sleep(delay)
        raise last_exc  # type: ignore[misc]

    def _ftp_connect_once(self) -> ftplib.FTP_TLS:
        """Open a single FTPS connection attempt (no retry)."""
        ftp: ftplib.FTP_TLS | None = None
        try:
            ctx = self._build_tls_context()

            ftp = _ImplicitFTP_TLS(context=ctx)
            ftp.connect(self._host, _FTPS_PORT, timeout=self._timeout)
            ftp.login(_FTPS_USERNAME, self._access_code)
            ftp.prot_p()  # Enable data channel encryption.
            self._validate_peer_certificate(
                self._extract_socket_cert(getattr(ftp, "sock", None)),
                transport="FTPS",
            )
            return ftp
        except Exception as exc:
            if ftp is not None:
                with contextlib.suppress(Exception):
                    ftp.close()
            exc_str = str(exc).lower()
            is_single_client = (
                isinstance(exc, (ConnectionResetError, ssl.SSLError))
                or "connection reset by peer" in exc_str
                or "tls" in exc_str and "handshake" in exc_str
            )
            if is_single_client:
                raise PrinterError(
                    _SINGLE_CLIENT_FTPS_MSG + self._other_clients_hint(),
                    cause=exc,
                ) from exc
            exc_lower = str(exc).lower()
            detail = f"FTPS connect to {self._host}:{_FTPS_PORT}: {exc}"
            if "530" in exc_lower or "login" in exc_lower or "auth" in exc_lower:
                raise self._files_turned_down(exc, detail) from exc
            if isinstance(exc, (TimeoutError, ConnectionRefusedError)) and self._signs_in_for_status():
                raise PrinterError(
                    "The printer is answering Kiln, but its file port is closed, so Kiln can't send it a file or "
                    f"read one. A firewall that blocks port {_FTPS_PORT} does this, and so does a printer that is "
                    f"not taking prints from Kiln. {takes_commands_only_with_both_switches()}",
                    cause=exc,
                    code=CODE_FILE_PORT_SHUT,
                    detail=detail,
                ) from exc
            if isinstance(exc, ConnectionRefusedError) or "connection refused" in exc_lower:
                words = (
                    f"The printer at {self._host} refused Kiln's file connection. It may be off, "
                    f"or a firewall may be blocking port {_FTPS_PORT}.\n"
                )
            else:
                words = f"Kiln couldn't open a file connection to the printer at {self._host}: {_plain_words.said(exc)}.\n"
            raise PrinterError(
                words + "Try again, or check the connection with `printer_status`.",
                cause=exc,
                detail=detail,
            ) from exc

    def _signs_in_for_status(self) -> bool | None:
        """Whether the printer takes Kiln's access code on its status
        connection: ``False`` when it turns the code down there too, ``None``
        when it does not answer."""
        try:
            self._ensure_mqtt()
        except PrinterError as exc:
            return False if exc.read_cause == CAUSE_WRONG_ACCESS_CODE else None
        return True

    def _files_turned_down(self, cause: Exception, detail: str, then: str = "") -> PrinterError:
        """The error for a sign-in the printer's file port turned down, worded by
        whether the status connection takes the same code."""
        if self._signs_in_for_status():
            return PrinterError(
                "The printer takes Kiln's access code for its status and turned Kiln down for files, so the code "
                f"is right and nothing was sent. {takes_commands_only_with_both_switches()}{then}",
                cause=cause,
                code=CODE_DEVELOPER_MODE_NEEDED,
                detail=detail,
            )
        return PrinterError(
            f"{refused_credential_advice('bambu')}{then}", cause=cause, code=CODE_REFUSED_ACCESS, detail=detail,
        )

    # ------------------------------------------------------------------
    # PrinterAdapter -- state queries
    # ------------------------------------------------------------------

    def _field_age_locked(self, field_name: str) -> float | None:
        """Seconds since a push last carried *field_name*, or ``None`` if none has."""
        seen = self._field_seen_at.get(field_name)
        if not seen:
            return None
        return max(0.0, time.monotonic() - seen)

    def _gcode_state_age_locked(self) -> float | None:
        """Seconds since a push last carried ``gcode_state``, or ``None``."""
        if not self._gcode_state_time:
            return None
        return max(0.0, time.monotonic() - self._gcode_state_time)

    def _build_state_from_cache(
        self,
        status: dict[str, Any],
        *,
        age: float | None = None,
        stale_after: float | None = None,
        feeder_age: float | None = None,
    ) -> PrinterState:
        """Convert a cached status dict into a :class:`PrinterState`.

        *feeder_age* is the age of the newest ``ams`` section; it dates the
        filament activity read from that section.
        """
        gcode_state = status.get("gcode_state", "unknown")
        if not isinstance(gcode_state, str):
            gcode_state = "unknown"
        # A1/A1 mini sends uppercase state values (e.g. "RUNNING", "IDLE").
        gcode_state = gcode_state.lower()

        mapped = _STATE_MAP.get(gcode_state, PrinterStatus.UNKNOWN)
        job_result = _JOB_RESULT_MAP.get(gcode_state)

        if mapped == PrinterStatus.ERROR:
            raw_error = status.get("print_error")
            error_val: int = -1
            if raw_error is not None:
                with contextlib.suppress(TypeError, ValueError):
                    error_val = int(raw_error)
                if _says_canceled(status, error_val):
                    mapped = PrinterStatus.IDLE
            job_result = (
                JobResult.CANCELLED if _says_canceled(status, error_val) else JobResult.FAILED
            )

        # Speed profile.
        spd_lvl = status.get("spd_lvl")
        spd_lvl_int: int | None = None
        if spd_lvl is not None:
            with contextlib.suppress(TypeError, ValueError):
                spd_lvl_int = int(spd_lvl)
        speed_name = _SPEED_PROFILE_NAMES.get(spd_lvl_int) if spd_lvl_int else None
        spd_mag = status.get("spd_mag")
        spd_mag_int: int | None = None
        if spd_mag is not None:
            with contextlib.suppress(TypeError, ValueError):
                spd_mag_int = int(spd_mag)

        print_error = status.get("print_error")
        print_error_int: int | None = None
        if print_error is not None:
            with contextlib.suppress(TypeError, ValueError):
                print_error_int = int(print_error)

        budget = stale_after if stale_after is not None else STALE_STATE_WARN_AGE

        device_type = device_type_from_serial(getattr(self, "_serial", ""))
        faults = compose_bambu_faults(status, device_type=device_type) or None
        if faults:
            bambu_own_video.explain_no_drive(faults, status)
        notices = [
            # A notice already explained for this printer says that, once.
            {**{k: v for k, v in f.items() if k != "reading"}, "text": f["reading"]} if f.get("nothing_to_do")
            else {**f, "text": f.get("screen_text") or said}
            for f in faults or () if f.get("kind") == "hms" and (said := notice_said(f["code"])) is not None
        ] or None
        if notices:
            told = {n["code"] for n in notices}
            faults = [f for f in faults or () if f.get("code") not in told] or None
        asked = self._slots_asked
        if asked is not None and asked.said:
            notices = [*(notices or ()), {"kind": SLOTS_NOTICE, "text": f"{asked.said} {SLOTS_LEFT}"}]
        if asked is not None and asked.nozzle_said:
            notices = [*(notices or ()), {"kind": SLOTS_NOTICE, "text": f"{asked.nozzle_said} {NOZZLE_LEFT}"}]
        cancel_code: int | None = None
        unread = names_a_cancel(print_error_int) and health_unread(status.get("hms"))
        # A list Kiln cannot read holds a start, and never stops a print that is running.
        carried_on = unread and mapped in BUSY_STATES and not stopped_by_a_fault(status.get("hms"))
        if carried_on or only_a_cancel(print_error_int, status.get("hms")):
            cancel_code, print_error_int = print_error_int, None
            faults = [f for f in faults or () if f.get("kind") != "print_error"] or None
        _note_standing_faults(self.name, faults)

        fault_note: str | None = None
        fault_remedy: str | None = None
        pause_kind: str | None = None
        if print_error_int:
            pretty = format_error_code(print_error_int)
            lead = next(
                (f for f in faults or () if f.get("kind") == "print_error"), None
            )
            if lead is None:
                fault = read_bambu_fault(
                    pretty or str(print_error_int), kind="print_error", device_type=device_type
                )
                reading, remedy = fault.reading, fault.remedy
            else:
                reading, remedy = lead["reading"], lead.get("remedy")
            pause = pause_named_by(print_error_int)
            if pause is not None and mapped in (PrinterStatus.PAUSED, PrinterStatus.PRINTING, PrinterStatus.BUSY):
                pause_kind, fault_remedy = pause.kind, pause.next
                fault_note = describe_pause(pretty, reading, paused=mapped is PrinterStatus.PAUSED)
            else:
                fault_note = describe_unacknowledged_fault(pretty, reading)
                if unread:
                    fault_note = CANCELED_AND_UNREAD_NOTE
                if pause is None:
                    fault_remedy = describe_fault_remedy(remedy, doing=mapped, reading=reading)

        chamber_sensor = chamber_sensor_for_model(self._chamber_lookup_model())
        chamber_temper, chamber_note = _reported_chamber(status, chamber_sensor)
        top_actual, top_target = status.get("nozzle_temper"), status.get("nozzle_target_temper")
        rack = _tool_on_the_head(status, running=mapped in BUSY_STATES)
        if rack is not None:
            active_tool, tool_note = rack.number, rack.note
            tool_actual, tool_target = rack.temps or (None, None)
            reported = rack.hottest or (None, None)
        else:
            active_tool = _active_nozzle(status)
            in_use, tool_note = _tool_in_use_temps(status)
            tool_actual, tool_target = in_use or (top_actual, top_target)
            reported = (top_actual, top_target) if in_use else (None, None)

        return PrinterState(
            connected=True,
            state=mapped,
            state_stale_after_seconds=round(budget, 1),
            last_job_result=job_result,
            active_tool=active_tool,
            changing_tool=True if rack is not None and rack.changing else None,
            tool_temp_actual=tool_actual,
            tool_temp_target=tool_target,
            tool_temp_note=tool_note,
            reported_nozzle_temp_actual=reported[0],
            reported_nozzle_temp_target=reported[1],
            bed_temp_actual=status.get("bed_temper"),
            bed_temp_target=status.get("bed_target_temper"),
            chamber_temp_actual=chamber_temper,
            chamber_sensor=chamber_sensor,
            chamber_note=chamber_note,
            cooling_fan_speed=status.get("cooling_fan_speed"),
            aux_fan_speed=status.get("big_fan1_speed"),
            chamber_fan_speed=None if self._has_no_chamber_fan() else status.get("big_fan2_speed"),
            heatbreak_fan_speed=status.get("heatbreak_fan_speed"),
            wifi_signal=status.get("wifi_signal"),
            nozzle_diameter=status.get("nozzle_diameter"),
            nozzle_type=status.get("nozzle_type"),
            speed_profile=speed_name,
            speed_magnitude=spd_mag_int,
            print_error=print_error_int,
            fault_note=fault_note,
            fault_remedy=fault_remedy,
            pause_kind=pause_kind,
            cancel_code=cancel_code,
            faults_unread=carried_on or None,
            faults=faults,
            notices=notices,
            state_age_seconds=round(age, 1) if age is not None else None,
            filament_activity=_filament_activity(
                status, evidence_age=feeder_age, stale_after=budget
            ),
            reported_stage=_reported_stage(status),
        )

    def read_nozzle_setting(self) -> NozzleSetting | None:
        """The nozzle this printer was told it has, from its own status report: with a nozzle on each side, the
        left one, beside the sizes on each side."""
        state = self.get_state()
        word, size, by_side = state.nozzle_type, state.nozzle_diameter, None
        if self._has_a_nozzle_on_each_side():
            from kiln.printers.bambu_nozzle_plan import LEFT, SIDE_NAMES, fitted_hotends

            with self._state_lock:
                fitted = fitted_hotends(self._last_status)
            if fitted or self.keeps_a_hotend_rack():
                word, size = next(((h.code, h.size_mm) for h in fitted if h.side == LEFT), (None, None))
                by_side = {side: tuple(sorted({h.size_mm for h in fitted if h.side == side})) for side in SIDE_NAMES}
        material = str(word or "").strip() or None
        diameter: float | None = None
        try:
            diameter = float(size) if size not in (None, "") else None
        except (TypeError, ValueError):
            diameter = None
        if material is None and diameter is None:
            return None
        return NozzleSetting(
            by_side=by_side,
            material=material,
            diameter_mm=diameter,
            source="bambu_mqtt_report",
            age_seconds=state.state_age_seconds,
            stale_after_seconds=state.state_stale_after_seconds,
            firmware_version=self._printer_firmware_version(),
        )

    def read_nozzle_clumping_detection(self) -> NozzleClumpingDetection | None:
        """The printer's own nozzle clumping detection setting, from its status report (:func:`decode_nozzle_clumping_switch`)."""
        state = self.get_state()
        if not state.connected:
            return None
        with self._state_lock:
            status = dict(self._last_status)
        decoded = decode_nozzle_clumping_switch(status)
        if decoded is None:
            return None
        source, supported, mode = decoded
        stamps = {
            "source": source,
            "age_seconds": state.state_age_seconds,
            "stale_after_seconds": state.state_stale_after_seconds,
            "firmware_version": self._printer_firmware_version(),
            "supported": supported,
        }
        if not supported:
            return NozzleClumpingDetection(enabled=None, **stamps)
        if mode is None:
            return NozzleClumpingDetection(
                enabled=None,
                unverified_reason=(
                    "the printer reported a nozzle clumping detection value "
                    "Kiln does not recognize"
                ),
                **stamps,
            )
        return NozzleClumpingDetection(enabled=mode != "off", mode=mode, **stamps)

    def _printer_firmware_version(self) -> str | None:
        """The printer firmware from the cached module list, when it holds one."""
        with self._state_lock:
            modules = list(self._fw_modules)
        for mod in modules:
            if isinstance(mod, dict) and str(mod.get("name") or "").casefold() == "ota":
                version = str(mod.get("sw_ver") or "").strip()
                return version or None
        return None

    def reported_firmware_version(self) -> str | None:
        """The OTA firmware version from the cached module list; no request."""
        return self._printer_firmware_version()

    def homed_axes_now(self) -> set[str] | None:
        """Which axes the printer says are homed, from a push it answers NOW."""
        self._ensure_mqtt()
        with self._state_lock:
            asked_at = self._gcode_state_time
        self._publish_command(
            {"pushing": {"sequence_id": self._next_seq(), "command": "pushall"}}
        )
        deadline = time.monotonic() + min(2.0, self._timeout / 2)
        while time.monotonic() < deadline:
            with self._state_lock:
                if self._gcode_state_time and self._gcode_state_time != asked_at:
                    flag = self._last_status.get("home_flag")
                    break
            time.sleep(0.05)
        else:
            return None
        if not isinstance(flag, int):
            return None
        return {axis for axis, bit in _HOMED_AXIS_BITS.items() if flag >> bit & 1}

    def homed_axes_field(self) -> str | None:
        return HOMED_AXES_FIELD

    def read_facts(self) -> dict[str, Any]:
        """Where Kiln reads this printer: its status connection's own port."""
        return {**super().read_facts(), "port": _MQTT_PORT}

    def get_state(self) -> PrinterState:
        """Retrieve the current printer state and temperatures."""
        if self._backoff.in_cooldown():
            with self._state_lock:
                age = time.monotonic() - self._last_state_time
                if (
                    self._last_status and age < self._cadence.stale_after_seconds()
                    and not self._backoff.failed_since(self._last_state_time)
                ):
                    logger.debug(
                        "In backoff cooldown; returning cached state (%.1fs old)",
                        age,
                    )
                    return self._build_state_from_cache(
                        dict(self._last_status),
                        age=self._gcode_state_age_locked(),
                        stale_after=self._cadence.stale_after_seconds(),
                        feeder_age=self._field_age_locked("ams"),
                    )
            logger.debug(
                "In backoff cooldown with no recent cached state; diagnosing"
            )
            return self._unreachable(self._backoff.why("MQTT reconnection is in backoff cooldown"))

        try:
            status = self._get_cached_status()
        except PrinterError as exc:
            return self._unreachable(exc)

        with self._state_lock:
            state_age = self._gcode_state_age_locked()
            stale_after = self._cadence.stale_after_seconds()
            feeder_age = self._field_age_locked("ams")
        state = self._build_state_from_cache(
            status, age=state_age, stale_after=stale_after, feeder_age=feeder_age
        )
        if not status:
            state.cause, state.remedy = CAUSE_SILENT, _NO_STATUS_YET
        return state

    def get_job(self) -> JobProgress:
        """Retrieve progress info for the active (or last) print job."""
        try:
            status = self._get_cached_status()
        except PrinterError:
            return JobProgress()

        file_name = _job_file_name(status)
        mc_percent = status.get("mc_percent")
        mc_remaining = status.get("mc_remaining_time")  # minutes

        completion: float | None = None
        if mc_percent is not None:
            completion = float(mc_percent)

        print_time_left_seconds: int | None = None
        if mc_remaining is not None:
            print_time_left_seconds = int(mc_remaining) * 60

        # A start is stamped with the print's name, never the plate's path.
        print_time_seconds: int | None = job_elapsed_seconds(
            self, (status.get("subtask_name") if is_plate_path(file_name) else file_name) or None
        )

        # Layer tracking.
        current_layer: int | None = None
        total_layers: int | None = None
        layer_num = status.get("layer_num")
        total_layer_num = status.get("total_layer_num")
        if layer_num is not None:
            with contextlib.suppress(TypeError, ValueError):
                current_layer = int(layer_num)
        if total_layer_num is not None:
            with contextlib.suppress(TypeError, ValueError):
                total_layers = int(total_layer_num)

        native_job_id = _first_real_job_id(
            status.get("task_id"), status.get("subtask_id"),
        )

        # Has this job already ENDED?
        ended_as = self._job_ending(status)
        # And is it the job the machine is running now?
        raw_state = status.get("gcode_state")
        running: bool | None = None
        if isinstance(raw_state, str):
            lowered = raw_state.lower()
            running = lowered in _PRINT_ACTIVE_STATES or lowered == "pause"

        return JobProgress(
            file_name=file_name if file_name else None,
            completion=completion,
            print_time_seconds=print_time_seconds,
            print_time_left_seconds=print_time_left_seconds,
            current_layer=current_layer,
            total_layers=total_layers,
            job_id=native_job_id,
            ended_as=ended_as,
            active=running,
            also_named=status.get("subtask_name") or None,
        )

    @staticmethod
    def _job_ending(status: dict[str, Any]) -> JobResult | None:
        """How the job in *status* ended, or ``None`` while it is running."""
        gcode_state = status.get("gcode_state")
        if not isinstance(gcode_state, str):
            return None
        gcode_state = gcode_state.lower()
        if gcode_state in _PRINT_ACTIVE_STATES or gcode_state == "pause":
            return None
        ended = _JOB_RESULT_MAP.get(gcode_state)
        if ended is not None:
            return ended
        if _STATE_MAP.get(gcode_state) is not PrinterStatus.ERROR:
            return None
        raw_error = status.get("print_error")
        if raw_error is None:
            return JobResult.FAILED
        try:
            return (
                JobResult.CANCELLED if _says_canceled(status, int(raw_error)) else JobResult.FAILED
            )
        except (TypeError, ValueError):
            return JobResult.FAILED

    def list_files(self) -> list[PrinterFile]:
        """Return a list of files stored on the printer's storage.

        The jobs Kiln put into internal storage are listed with whatever the
        file server holds; a printer that takes jobs into internal storage and
        reports no storage stick has nothing on its file server to ask about.
        """
        kept = self._internal_job_files()
        if self._stick_state() == _STICK_NONE and self._prints_from_internal_storage():
            return kept
        if not kept:
            return self._list_file_server()
        try:
            served = self._list_file_server()
        except PrinterError:
            return kept
        names = {f.name for f in kept}
        return kept + [f for f in served if f.name not in names]

    def file_list_note(self) -> str | None:
        if self._stick_state() == _STICK_NONE and self._prints_from_internal_storage():
            return _ONLY_KILNS_JOBS
        return None

    def _internal_job_files(self) -> list[PrinterFile]:
        """The jobs this adapter put into internal storage, as files."""
        from kiln.printers.bambu_file_tunnel import internal_job_url

        with self._state_lock:
            jobs = list(self._internal_jobs.items())
        return [
            PrinterFile(name=name, path=internal_job_url(name), size_bytes=size, date=int(sent))
            for name, (size, sent) in jobs
        ]

    def _list_file_server(self) -> list[PrinterFile]:
        """The files the printer's file server (FTPS) holds."""
        try:
            ftp = self._ftp_connect()
        except PrinterError:
            raise

        try:
            storage_path = self._detect_storage_path(ftp)

            # Try MLSD first (rich metadata: name, size, modify time).
            try:
                return self._list_via_mlsd(ftp, storage_path)
            except ftplib.error_perm as exc:
                # Some servers reject MLSD; fall back to the next listing command.
                if str(exc)[:3] not in ("500", "502"):
                    raise
                logger.info("MLSD not supported (%s), falling back to NLST", str(exc)[:3])

            # Fallback: NLST (filenames only).
            try:
                return self._list_via_nlst(ftp, storage_path)
            except Exception:
                logger.info("NLST failed, falling back to LIST")

            # Last resort: LIST (raw text parsing)
            try:
                return self._list_via_list(ftp, storage_path)
            except ftplib.error_perm as exc:
                if not str(exc).startswith("550"):
                    raise
                logger.info(
                    "LIST returned 550 (not supported), falling back to NLST"
                )
                return self._list_via_nlst(ftp, storage_path)
        except PrinterError:
            raise
        except Exception as exc:
            raise PrinterError(
                f"Kiln couldn't list the printer's files: {_plain_words.said(exc)}. "
                "If the SD card was just formatted, its model folder may need to be made again. "
                "Try `printer_files` again; if it keeps failing, check the connection with `printer_status`.",
                cause=exc,
            ) from exc
        finally:
            try:
                ftp.quit()
            except Exception as exc:
                logger.debug("Failed to quit FTP session after listing files: %s", exc)

    def _list_via_mlsd(
        self, ftp: ftplib.FTP_TLS, storage_path: str,
    ) -> list[PrinterFile]:
        """List files using MLSD (rich metadata: name, size, modify time)."""
        entries: list[PrinterFile] = []
        for name, facts in ftp.mlsd(f"{storage_path}/"):
            if name in (".", ".."):
                continue
            if facts.get("type") == "dir":
                continue

            size_str = facts.get("size")
            size = int(size_str) if size_str else None

            modify = facts.get("modify")
            date_ts: int | None = None
            if modify:
                try:
                    import datetime

                    dt = datetime.datetime.strptime(modify, "%Y%m%d%H%M%S")
                    date_ts = int(dt.timestamp())
                except (ValueError, OSError):
                    pass

            entries.append(
                PrinterFile(
                    name=name,
                    path=f"{storage_path}/{name}",
                    size_bytes=size,
                    date=date_ts,
                )
            )
        return entries

    def _list_via_nlst(
        self, ftp: ftplib.FTP_TLS, storage_path: str,
    ) -> list[PrinterFile]:
        """List files using NLST (filenames only, no metadata)."""
        names = ftp.nlst(f"{storage_path}/")
        entries: list[PrinterFile] = []
        for raw_name in names:
            name = raw_name.rsplit("/", 1)[-1] if "/" in raw_name else raw_name
            if name in (".", ".."):
                continue
            entries.append(
                PrinterFile(
                    name=name,
                    path=f"{storage_path}/{name}",
                    size_bytes=None,
                    date=None,
                )
            )
        return entries

    def _list_via_list(
        self, ftp: ftplib.FTP_TLS, storage_path: str,
    ) -> list[PrinterFile]:
        """List files using LIST (raw text, parse filenames from output)."""
        lines: list[str] = []
        ftp.retrlines(f"LIST {storage_path}/", lines.append)
        entries: list[PrinterFile] = []
        for line in lines:
            parts = line.split()
            if not parts:
                continue
            name = parts[-1]
            if name in (".", ".."):
                continue
            # Skip directories (Unix-style listing: first char is 'd').
            if line.startswith("d"):
                continue
            size: int | None = None
            if len(parts) >= 5:
                with contextlib.suppress(ValueError):
                    size = int(parts[4])
            entries.append(
                PrinterFile(
                    name=name,
                    path=f"{storage_path}/{name}",
                    size_bytes=size,
                    date=None,
                )
            )
        return entries

    # ------------------------------------------------------------------
    # PrinterAdapter -- file management
    # ------------------------------------------------------------------

    def _detect_storage_path(self, ftp: ftplib.FTP_TLS) -> str:
        """The folder on the printer's file server that holds print jobs, remembered for the next start.

        The first named job folder that answers; when none does, the server's
        top folder (:data:`_ROOT_STORAGE`), except on an SD-card family.
        """
        cache = f"/{_BAMBU_FTP_URL_DIR}"
        if self._printer_model in _BAMBU_FTP_URL_MODELS:
            candidates = (cache, "/model", "/sdcard")
        else:
            candidates = ("/model", "/sdcard", cache)
        for path in candidates:
            try:
                ftp.cwd(path)
            except ftplib.error_perm:
                continue
            logger.debug("Detected Bambu storage path: %s", path)
            self._last_storage_path = path
            return path
        if not self._keeps_jobs_on_sd_card():
            try:
                ftp.cwd("/")
            except ftplib.error_perm:
                pass
            else:
                logger.info(
                    "No Bambu job folder (tried %s); storing in the file server's top folder.", ", ".join(candidates)
                )
                self._last_storage_path = _ROOT_STORAGE
                return _ROOT_STORAGE
        # Nothing answered
        logger.warning(
            "No Bambu storage directory answered CWD (tried %s); falling "
            "back to /sdcard. Uploads may land where the firmware does not "
            "look.",
            ", ".join(candidates),
        )
        return "/sdcard"

    def _keeps_jobs_on_sd_card(self) -> bool:
        """Whether the declared model, the serial or the firmware names an SD-card family (:data:`_SD_CARD_FAMILIES`)."""
        serial_family, mqtt_family, _ = self._identity_families()
        declared = self._printer_model.removeprefix("bambu_")
        return any(family in _SD_CARD_FAMILIES for family in (declared, serial_family, mqtt_family) if family)

    def _has_no_chamber_fan(self) -> bool:
        """Whether the declared model, the serial or the firmware names an open-frame family (:data:`_NO_CHAMBER_FAN_FAMILIES`).

        Read without the state lock: the state is built while that lock is held.
        """
        try:
            declared = str(getattr(self, "_printer_model", "") or "").removeprefix("bambu_")
            named = {declared, _BAMBU_MODEL_FAMILIES.get(str(getattr(self, "_serial", "") or "")[:3].upper())}
            for mod in tuple(getattr(self, "_fw_modules", None) or ()):
                if isinstance(mod, dict) and not _is_accessory_module(mod.get("name", "")):
                    named.add(_BAMBU_MODEL_FAMILIES.get(str(mod.get("product_name") or "").strip()))
            return any(family in _NO_CHAMBER_FAN_FAMILIES for family in named if family)
        except Exception:  # noqa: BLE001 -- a model nobody can name keeps its reading
            return False

    def _stick_state(self) -> int | None:
        """The storage-stick state the printer last reported (:func:`storage_stick_state`)."""
        with self._state_lock:
            return storage_stick_state(self._last_status)

    def _prints_from_internal_storage(self) -> bool:
        """Whether the printer can print from internal storage with no stick: its own report, else its model family."""
        with self._state_lock:
            able = prints_from_internal_storage(self._last_status)
        if able is not None:
            return able
        if self._keeps_jobs_on_sd_card():
            return False
        serial_family, mqtt_family, _ = self._identity_families()
        declared = self._printer_model.removeprefix("bambu_")
        return any(f in _INTERNAL_STORAGE_FAMILIES for f in (declared, serial_family, mqtt_family) if f)

    def _sends_jobs_to_internal_storage(self) -> bool:
        """Whether a job goes into the printer's internal storage through its file port, not to its file server.

        Yes when the printer can print from internal storage and reports that
        no working storage stick is in it.  A working stick, or a printer that
        has not reported its stick, keeps the file server.
        """
        stick = self._stick_state()
        return stick is not None and stick != _STICK_READY and self._prints_from_internal_storage()

    def _kept_internally(self, file_name: str) -> bool:
        """Whether *file_name* is a job in internal storage, where the file server cannot reach it."""
        name = posixpath.basename(str(file_name or "").strip())
        with self._state_lock:
            if name in self._internal_jobs:
                return True
        return self._stick_state() == _STICK_NONE and self._sends_jobs_to_internal_storage()

    def keeps_job_inside(self, file_name: str) -> bool:
        """Whether *file_name* is in internal storage, so the printer cannot hand it back."""
        return self._kept_internally(file_name)

    def upload_file(self, file_path: str) -> UploadResult:
        """Upload a file to the printer via FTPS."""
        abs_path = os.path.abspath(file_path)
        if not os.path.isfile(abs_path):
            raise FileNotFoundError(f"Local file not found: {abs_path}")

        filename = os.path.basename(abs_path)

        from kiln.printers.bambu_3mf import ARCHIVE_NOT_READY, archive_refusal_words, bambu_archive_problems

        problems = bambu_archive_problems(abs_path)
        if problems:
            lacks = "; ".join(problems)
            logger.warning("Not sending %s: %s", filename, lacks)
            raise PrinterError(archive_refusal_words(filename, problems), detail=lacks, code=ARCHIVE_NOT_READY)

        with self._state_lock:
            heard = bool(self._last_status)
        if not heard and self._prints_from_internal_storage():
            # Where the job goes turns on the printer's report of its stick: ask a printer not heard from yet.
            with contextlib.suppress(Exception):
                self._get_cached_status()
        if self._sends_jobs_to_internal_storage():
            return self._upload_to_internal_storage(abs_path, filename)

        try:
            ftp = self._ftp_connect()
        except PrinterError:
            raise

        storage_path: str | None = None
        try:
            storage_path = self._detect_storage_path(ftp)
            self._last_storage_path = storage_path
            with open(abs_path, "rb") as fh:
                ftp.storbinary(f"STOR {storage_path}/{filename}", fh)
            with self._state_lock:
                self._internal_jobs.pop(filename, None)
            return UploadResult(
                success=True,
                file_name=filename,
                message=f"Sent {fence(filename)} to the printer ({storage_path}/).",
            )
        except PermissionError as exc:
            raise PrinterError(
                f"Kiln isn't allowed to read {abs_path} on this computer.",
                cause=exc,
            ) from exc
        except Exception as exc:
            exc_lower = str(exc).lower()
            if storage_path == _ROOT_STORAGE and "553" in exc_lower:
                words = (
                    "The printer would not store the file. On a printer whose file connection reaches only "
                    "a USB stick, that means no stick is inserted, or it is full or read-only: check the stick.\n"
                )
            elif "550" in exc_lower or "no such file" in exc_lower:
                words = (
                    f"The printer's storage folder may be missing ({_plain_words.said(exc)}).\n"
                    "Try reformatting the SD card on the printer's touchscreen.\n"
                )
            elif "timed out" in exc_lower or isinstance(exc, TimeoutError):
                words = "The upload timed out: the connection dropped partway. Check the network.\n"
            else:
                words = f"The upload didn't finish: {_plain_words.said(exc)}.\n"
            raise PrinterError(
                words + "Then try `upload_file` again.",
                cause=exc,
                detail=f"FTPS upload: {exc}",
            ) from exc
        finally:
            try:
                ftp.quit()
            except Exception as exc:
                logger.debug("Failed to quit FTP session after upload: %s", exc)

    def _upload_to_internal_storage(self, abs_path: str, filename: str) -> UploadResult:
        """Put *filename* into the printer's internal storage through its file port (6000)."""
        from kiln.printer_support import REPORT_INVITE
        from kiln.printers import bambu_file_tunnel as tunnel

        untried = _INTERNAL_STORAGE_UNTRIED + REPORT_INVITE + "."
        if not filename.lower().endswith(".3mf"):
            raise PrinterError(
                f"Kiln did not send {fence(filename)}: this printer takes print jobs into its internal "
                "storage as .3mf files, and bare G-code can't be started from there. Wrap it with "
                "`wrap_gcode_as_3mf`, then upload the .gcode.3mf it makes."
            )
        retry = (
            "Kiln did not send the file any other way. To send through a USB stick instead, insert one in "
            "the printer and let the printer show it, then try `upload_file` again.\n  " + untried
        )
        sock: ssl.SSLSocket | None = None
        try:
            try:
                raw = socket.create_connection((self._host, tunnel.FILE_PORT), timeout=self._timeout)
            except OSError as exc:
                raise PrinterError(
                    f"The printer at {self._host} didn't answer on its file port ({tunnel.FILE_PORT}), "
                    "which this printer takes print jobs through when no USB stick is in it. It may be "
                    "off, or a firewall may be blocking that port.\n" + retry,
                    cause=exc,
                    detail=f"file port connect {self._host}:{tunnel.FILE_PORT}: {exc}",
                ) from exc
            try:
                sock = self._build_tls_context().wrap_socket(raw, server_hostname=self._host)
            except (OSError, ssl.SSLError) as exc:
                raw.close()
                raise PrinterError(
                    "The printer's file port answered but wouldn't finish a secure connection.\n" + retry,
                    cause=exc,
                    detail=f"file port TLS handshake: {exc}",
                ) from exc
            self._validate_peer_certificate(self._extract_socket_cert(sock), transport="File port")
            sent = tunnel.send_job(sock, self._access_code, abs_path, filename, answer_timeout=float(self._timeout))
        except tunnel.FileTunnelError as exc:
            detail = f"file port {exc.stage}: {exc}" + (f" (result {exc.result})" if exc.result is not None else "")
            if exc.stage == tunnel.SIGN_IN:
                raise self._files_turned_down(exc, detail, "\n" + retry) from exc
            if exc.stage in (tunnel.SESSION, tunnel.START):
                words = (
                    f"The printer would not take {fence(filename)} into its internal storage: {_plain_words.said(exc)}. "
                    "Check the printer's screen for a message, and that it is not busy with another job.\n"
                )
            else:
                words = (
                    f"Sending {fence(filename)} into the printer's internal storage didn't finish: {_plain_words.said(exc)}. "
                    "Check the network between this computer and the printer.\n"
                )
            raise PrinterError(
                words + retry,
                cause=exc,
                detail=detail,
            ) from exc
        except PermissionError as exc:
            raise PrinterError(f"Kiln isn't allowed to read {abs_path} on this computer.", cause=exc) from exc
        finally:
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.close()

        with self._state_lock:
            self._internal_jobs.pop(filename, None)
            self._internal_jobs[filename] = (sent.size, time.time())
            while len(self._internal_jobs) > _INTERNAL_JOBS_KEPT:
                self._internal_jobs.pop(next(iter(self._internal_jobs)))
        self._last_storage_path = _INTERNAL_STORAGE
        replaced = " It replaced the job the printer kept under that name." if sent.replaced else ""
        return UploadResult(
            success=True,
            file_name=filename,
            message=f"Sent {fence(filename)} into the printer's internal storage.{replaced} {untried}",
        )

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------

    def wrap_gcode_as_3mf(
        self,
        gcode_path: str,
        *,
        hotend_temp: int | None = None,
        bed_temp: int | None = None,
        filament_type: str | None = None,
        source_3mf_path: str | None = None,
        num_filaments: int = 1,
        filament_colors: list[str] | None = None,
        filament_types: list[str] | None = None,
        stl_paths: list[str] | None = None,
        resume_mode: bool = False,
        quiet_start: dict[str, Any] | None = None,
        lift_floor_mm: float | None = None,
        bed_type: str | None = None,
        stand_in_preview: bool = True,
    ) -> str:
        """Wrap PrusaSlicer gcode in a Bambu-compatible 3MF.

        A file sliced for more than one nozzle gets the slicer's own package
        instead (:func:`~kiln.printers.bambu_3mf.multi_nozzle_print_package`).
        """
        from kiln.printers.bambu_3mf import (
            TEXTURED_PLATE,
            BambuPrintSettings,
            build_bambu_3mf,
            model_for_print_file,
            multi_nozzle_print_package,
        )

        abs_path = os.path.abspath(gcode_path)
        if not os.path.isfile(abs_path):
            raise FileNotFoundError(f"Gcode file not found: {abs_path}")
        package = multi_nozzle_print_package(
            abs_path, quiet_start=quiet_start, lift_floor_mm=lift_floor_mm, resume_mode=resume_mode,
        )
        if package is not None:
            try:
                from kiln.monitor_twin import note_wrapped

                note_wrapped(abs_path, package)
            except Exception:  # noqa: BLE001 — bookkeeping never blocks a wrap
                logger.debug("monitor-twin wrap note failed", exc_info=True)
            return package

        gcode_body = Path(abs_path).read_text(encoding="utf-8")
        stem = Path(abs_path).stem
        if quiet_start is not None and not stem.endswith("_quiet"):
            stem = f"{stem}_quiet"
        output_path = os.path.join(os.path.dirname(abs_path), f"{stem}.3mf")

        if not filament_colors and num_filaments == 1:
            loaded = self.active_filament_color()
            if loaded:
                filament_colors = [loaded]

        settings = BambuPrintSettings(
            hotend_temp=hotend_temp,
            bed_temp=bed_temp,
            filament_type=filament_type,
            model_name=stem,
            num_filaments=num_filaments,
            filament_colors=filament_colors,
            filament_types=filament_types,
            bed_type=bed_type or TEXTURED_PLATE,
        )

        result = build_bambu_3mf(
            gcode_body,
            output_path,
            settings=settings,
            source_3mf_path=source_3mf_path,
            stl_paths=stl_paths,
            resume_mode=resume_mode,
            printer_model=model_for_print_file(self._printer_model, model_of_serial(self._serial)),
            quiet_start=quiet_start,
            lift_floor_mm=lift_floor_mm,
            stand_in_preview=stand_in_preview,
        )
        try:
            from kiln.monitor_twin import note_wrapped

            note_wrapped(abs_path, result.output_path)
        except Exception:  # noqa: BLE001 — bookkeeping never blocks a wrap
            logger.debug("monitor-twin wrap note failed", exc_info=True)
        return result.output_path

    # ------------------------------------------------------------------
    # PrinterAdapter -- print control
    # ------------------------------------------------------------------

    def _wait_for_print_start(
        self,
        timeout: float = 15.0,
        poll_interval: float = 1.0,
        sent_at: float | None = None,
        expected_job: str | None = None,
    ) -> tuple[str, int | None]:
        """Poll MQTT cache until the printer reports the start."""
        deadline = time.monotonic() + timeout
        last_error: int | None = None
        # A cancel code read before the wait is not taken as an answer to this start.
        with self._state_lock:
            held = _int_or_none(self._last_status.get("print_error"))
        held = held if names_a_cancel(held) else None
        while time.monotonic() < deadline:
            with self._state_lock:
                stale = (
                    sent_at is not None and self._last_state_time < sent_at
                )
                state = "" if stale else str(
                    self._last_status.get("gcode_state", "")
                ).lower()
                raw_err = None if stale else self._last_status.get("print_error")
                if expected_job:
                    state_at = self._gcode_state_time
                    if state_at < (sent_at or 0) or not self._reports_job_locked(expected_job, sent_at or 0):
                        state, raw_err = "", None
            if held is not None and _int_or_none(raw_err) == held and state not in _PRINT_ACTIVE_STATES:
                time.sleep(poll_interval)
                continue
            if raw_err is not None:
                with contextlib.suppress(TypeError, ValueError):
                    err_val = int(raw_err)
                    if err_val != 0:
                        last_error = err_val
            if state in _PRINT_ACTIVE_STATES:
                return state, last_error
            if state == "failed" and (last_error or raw_err is None):
                return "failed", last_error
            if last_error is not None and state in ("idle", "finish"):
                return "failed", last_error
            time.sleep(poll_interval)
        if held is not None:
            with self._state_lock:
                showing = _int_or_none(self._last_status.get("print_error"))
                state = str(self._last_status.get("gcode_state", "")).lower()
            if showing == held and state in ("failed", "idle", "finish"):
                return "not_confirmed", None
        return "timeout", last_error

    #: How long a start waits for the printer to run its job and say which slots it took.
    _SLOTS_TAKEN_WAIT_S: float = 8.0

    def _wait_for_slots_taken(
        self, asked: SlotsAsked, state: str, error: int | None, *, until_running: bool,
    ) -> tuple[str, int | None]:
        """Wait, after an accepted start that named slots, until the printer has said which it took (and, with
        *until_running*, runs the job); the job's state then, and the printer's error when it ended the job."""
        deadline = time.monotonic() + self._SLOTS_TAKEN_WAIT_S
        while time.monotonic() < deadline:
            with self._state_lock:
                now = str(self._last_status.get("gcode_state") or "").lower()
                raw = _int_or_none(self._last_status.get("print_error"))
            if now == "failed":
                return now, raw or error
            state = now if now in _PRINT_ACTIVE_STATES else state
            if asked.agrees is not None and (state == "running" or not until_running):
                break
            time.sleep(0.25)
        return state, error

    @staticmethod
    def _compute_file_md5(file_path: str) -> str:
        """Compute the MD5 hex digest of a local file."""
        md5 = hashlib.md5()
        with open(file_path, "rb") as fh:
            for chunk in iter(lambda: fh.read(8192), b""):
                md5.update(chunk)
        return md5.hexdigest()

    def _check_ams_color_mismatch(
        self,
        file_path: str,
        plate_number: int,
        ams_mapping: list[int],
    ) -> list[str]:
        """Check if 3MF expected filament colors match what's in the AMS."""
        warnings: list[str] = []
        try:
            expected_colors = self._detect_3mf_filaments(file_path, plate_number)
            if not expected_colors:
                return warnings

            ams_info = self.get_ams_status()
            loaded_trays: dict[int, str] = {}
            for found in _reading_slots(ams_info):
                tray_color = found.tray.get("tray_color", "")
                if found.tray_id is not None and tray_color:
                    loaded_trays[found.tray_id] = tray_color[:6].upper()

            for i, slot in enumerate(ams_mapping):
                if i >= len(expected_colors):
                    break
                expected_hex = expected_colors[i].lstrip("#").upper()[:6]
                loaded_hex = loaded_trays.get(slot, "")
                if loaded_hex and expected_hex and expected_hex != loaded_hex:
                    msg = (
                        f"AMS color mismatch: plate {plate_number} filament {i} "
                        f"expects #{expected_hex} but {_describe_tray_id(slot, reading=ams_info)} has "
                        f"#{loaded_hex} loaded."
                    )
                    logger.warning("%s", msg)
                    warnings.append(msg)
        except Exception:
            logger.debug("AMS color mismatch check failed", exc_info=True)
        return warnings

    @staticmethod
    def _read_3mf_plate_meta(
        file_path: str,
        plate_number: int = 1,
    ) -> dict[str, Any] | None:
        """Read plate metadata from a 3MF archive."""
        import json

        try:
            with UntrustedZipFile(file_path, "r") as zf:
                meta_name = f"Metadata/plate_{plate_number}.json"
                if meta_name not in zf.namelist():
                    return None
                with zf.open(meta_name) as mf:
                    return json.loads(mf.read())
        except Exception:
            logger.debug("Could not read 3MF plate metadata from %s", file_path, exc_info=True)
        return None

    @staticmethod
    def _detect_3mf_filaments(
        file_path: str,
        plate_number: int = 1,
    ) -> list[str] | None:
        """Extract filament color list from a 3MF's plate metadata."""
        meta = BambuAdapter._read_3mf_plate_meta(file_path, plate_number)
        if meta is None:
            return None
        colors = meta.get("filament_colors")
        if isinstance(colors, list) and len(colors) >= 1:
            return colors
        return None

    @staticmethod
    def _build_ams_mapping_from_3mf(
        file_path: str,
        plate_number: int = 1,
    ) -> list[int] | None:
        """Build an ``ams_mapping`` array from 3MF plate metadata."""
        meta = BambuAdapter._read_3mf_plate_meta(file_path, plate_number)
        if meta is None:
            return None

        filament_ids = meta.get("filament_ids")
        colors = meta.get("filament_colors")

        # Need at least 2 filaments for multi-material.
        if not isinstance(colors, list) or len(colors) < 2:
            return None

        if not isinstance(filament_ids, list) or len(filament_ids) != len(colors):
            return list(range(len(colors)))

        max_id = max(filament_ids)
        mapping = [-1] * (max_id + 1)
        for tray_idx, fid in enumerate(filament_ids):
            mapping[fid] = tray_idx
        return mapping

    @staticmethod
    def filament_count_3mf(file_path: str, plate_number: int = 1) -> int | None:
        """Number of filaments a 3MF plate declares, or ``None`` if the plate metadata can't be read."""
        meta = BambuAdapter._read_3mf_plate_meta(file_path, plate_number)
        if meta is None:
            return None
        colors = meta.get("filament_colors")
        if isinstance(colors, list):
            return len(colors)
        ids = meta.get("filament_ids")
        if isinstance(ids, list):
            return len(ids)
        return None

    @staticmethod
    def _detect_3mf_printer_model(
        file_path: str,
        *,
        plate_number: int = 1,
    ) -> str | None:
        """Extract the printer model from a 3MF's metadata."""
        import xml.etree.ElementTree as ET

        try:
            with UntrustedZipFile(file_path, "r") as zf:
                # 1. Check plate JSON metadata.
                meta_name = f"Metadata/plate_{plate_number}.json"
                if meta_name in zf.namelist():
                    with zf.open(meta_name) as mf:
                        meta = json.loads(mf.read())
                    model = meta.get("printer_model")
                    if isinstance(model, str) and model.strip():
                        return model.strip()

                # 2. Check XML config files for printer model info.
                for config_name in (
                    "Metadata/model_settings.config",
                    "Metadata/slice_info.config",
                ):
                    if config_name not in zf.namelist():
                        continue
                    with zf.open(config_name) as cf:
                        try:
                            tree = ET.parse(cf)
                        except ET.ParseError:
                            continue
                        root = tree.getroot()
                        # Look for <machine> or <printer_model> text.
                        for tag in ("machine", "printer_model"):
                            elem = root.find(f".//{tag}")
                            if elem is not None and elem.text and elem.text.strip():
                                return elem.text.strip()
                        # Also check attributes on the root or config elements.
                        for elem in root.iter():
                            for attr in ("printer_model", "machine"):
                                val = elem.get(attr, "").strip()
                                if val:
                                    return val
        except Exception:
            logger.debug(
                "Could not read 3MF printer model from %s",
                file_path,
                exc_info=True,
            )
        return None

    def _check_printer_model_mismatch(
        self,
        file_path: str,
        *,
        plate_number: int = 1,
    ) -> list[str]:
        """Check if a 3MF was sliced for a different printer model."""
        warnings: list[str] = []
        try:
            sliced_model = self._detect_3mf_printer_model(
                file_path, plate_number=plate_number,
            )
            if not sliced_model:
                return warnings

            sliced_family = _BAMBU_MODEL_FAMILIES.get(sliced_model)
            if not sliced_family:
                logger.debug(
                    "Unknown 3MF printer model %r — skipping mismatch check",
                    sliced_model,
                )
                return warnings

            # Identify the connected printer family from the serial prefix.
            serial_prefix = self._serial[:3] if len(self._serial) >= 3 else ""
            connected_family = _BAMBU_MODEL_FAMILIES.get(serial_prefix)
            if not connected_family:
                logger.debug(
                    "Unknown serial prefix %r — skipping mismatch check",
                    serial_prefix,
                )
                return warnings

            if sliced_family != connected_family:
                msg = (
                    f"Printer profile mismatch: 3MF was sliced for "
                    f"{sliced_model} ({sliced_family}) but the connected "
                    f"printer is {connected_family} (serial {self._serial}). "
                    f"Wrong printer profile means wrong speeds, accelerations, "
                    f"and firmware-specific gcode — this may cause print "
                    f"failures. Re-slice with the correct printer profile."
                )
                logger.warning("%s", msg)
                warnings.append(msg)
        except Exception:
            logger.debug("Printer model mismatch check failed", exc_info=True)
        return warnings

    def _validate_3mf_filament_ids(
        self,
        file_path: str,
        plate_number: int = 1,
    ) -> list[str]:
        """Check if a 3MF references filament slots that exceed AMS capacity."""
        import json

        issues: list[str] = []
        try:
            with UntrustedZipFile(file_path, "r") as zf:
                meta_name = f"Metadata/plate_{plate_number}.json"
                if meta_name not in zf.namelist():
                    return issues
                with zf.open(meta_name) as mf:
                    meta = json.loads(mf.read())

            filament_ids = meta.get("filament_ids")
            if not isinstance(filament_ids, list) or not filament_ids:
                return issues

            ams_info = self.get_ams_status()
            names = [found.name for found in _reading_slots(ams_info)]
            total_slots = len(names)

            if total_slots == 0:
                return issues

            max_id = max(filament_ids)
            if max_id >= total_slots:
                issues.append(
                    f"3MF plate {plate_number} references filament profile "
                    f"index {max_id} but your AMS only has {total_slots} "
                    f"tray(s) ({', '.join(names)}). This file was "
                    f"likely sliced with a multi-filament project that "
                    f"doesn't match your AMS setup. Re-slice the model in "
                    f"BambuStudio/OrcaSlicer with only your installed "
                    f"filaments, or provide an explicit --ams-mapping naming "
                    f"the printer's tray id for each filament (see ams_status)."
                )
        except PrinterError:
            logger.debug("Could not query AMS for filament_ids validation", exc_info=True)
        except Exception:
            logger.debug("Could not validate 3MF filament_ids from %s", file_path, exc_info=True)
        return issues

    def _build_print_url(self, basename: str) -> str:
        """Build the job URL for the MQTT print command.

        A job in internal storage (or any job, when nothing was sent this session to a
        printer that keeps jobs there) is ``brtc://emmc/<name>``; the top folder is ``ftp://<name>``.
        """
        from kiln.printers.bambu_file_tunnel import internal_job_url

        with self._state_lock:
            internal = basename in self._internal_jobs
        if internal or (self._last_storage_path is None and self._sends_jobs_to_internal_storage()):
            return internal_job_url(basename)
        if self._last_storage_path == _ROOT_STORAGE:
            return f"ftp://{basename}"
        if self._printer_model in _BAMBU_FTP_URL_MODELS:
            return f"ftp://{_BAMBU_FTP_URL_DIR}/{basename}"
        if self._last_storage_path == f"/{_BAMBU_FTP_URL_DIR}":
            if self._keeps_jobs_on_sd_card():
                return f"file:///sdcard/{_BAMBU_FTP_URL_DIR}/{basename}"
            return f"ftp://{_BAMBU_FTP_URL_DIR}/{basename}"
        return f"file:///sdcard/model/{basename}"

    def rack_side_hold(self, file_name: str, path: Any, plate: int, *, resume: bool = False) -> dict[str, str] | None:
        """The refusal for a file whose start can't say which hotend on this printer's rack to use, *resume* for
        one that goes on with a print; ``None`` for any other."""
        from kiln.printers.bambu_nozzle_plan import start_hold

        return start_hold(file_name, path, plate, resume=resume) if self.keeps_a_hotend_rack() else None

    def rack_start_refusal(
        self, file_name: str, path: str, plate: int, *, trays: Any = None, use_ams: Any = None,
    ) -> dict[str, str] | None:
        """Why a print from this printer's rack can't be started as things stand, by the printer's own answer
        about its hotends; ``None`` when it can, and for a print that uses none of them."""
        if self._prints_from_the_rack(path, plate, {}) is not True:
            return None
        from kiln.printers.bambu_nozzle_plan import settled_start

        name = os.path.basename(file_name)
        return self._rack_hold(name, path, plate, use_ams=use_ams) or settled_start(self, name, path, plate, trays).refused

    def _rack_hold(
        self, name: str, path: Any, plate: int, *, use_ams: Any = None, resume: bool = False,
    ) -> dict[str, str] | None:
        """The refusal for a start from the rack that needs nothing asked of the printer."""
        from kiln.printers.bambu_nozzle_plan import held

        if (refused := self.rack_side_hold(name, path, plate, resume=resume)) is not None or use_ams is not False:
            return refused
        return held(name, (
            "this start was told not to use the printer's AMS, and Kiln starts a print from this printer's right side "
            "only from the AMS for now"
        ), "Start it again without that.")

    def _prints_from_the_rack(self, file_name: str, plate: int, kwargs: dict[str, Any]) -> bool | None:
        """Whether this start uses a hotend from this printer's rack; ``None`` when Kiln has no copy of the file
        on this computer, or the file doesn't say."""
        if not self.keeps_a_hotend_rack():
            return False
        from kiln.printers.bambu_nozzle_plan import RIGHT, sides_of_file
        from kiln.printers.print_gate import _resolve_local_job

        path = _resolve_local_job(file_name, kwargs)
        sides = sides_of_file(path, plate) if path else frozenset()
        return RIGHT in sides if sides else None

    def _lists_fresh_locked(self) -> bool:
        """Whether the printer listed its filament slots and its nozzles a moment ago."""
        budget = min(self._cadence.stale_after_seconds(), STALE_STATE_WARN_AGE)
        ages = [self._field_age_locked(key) for key in ("ams_slots", "rack_tools")]
        return all(age is not None and age <= budget for age in ages)

    def _fresh_report(self) -> dict[str, Any] | None:
        """The printer's report with its slots and nozzles as they are now, asked for again when they were
        listed too long ago; ``None`` when it sends none."""
        self._ensure_mqtt()
        deadline, asked = time.monotonic() + min(2.0, self._timeout / 2), False
        while True:
            with self._state_lock:
                if self._lists_fresh_locked():
                    return copy.deepcopy(self._last_status)
            if time.monotonic() >= deadline:
                return None
            if not asked:
                self._publish_command({"pushing": {"sequence_id": self._next_seq(), "command": "pushall"}})
                asked = True
            time.sleep(0.05)

    #: How long the printer has to answer a question asked before a start.
    _ANSWER_WAIT_S: float = 10.0

    def _answer_to(self, question: dict[str, Any]) -> dict[str, Any] | None:
        """The printer's answer to *question*, known by the number it was asked under; ``None`` when none comes in time."""
        number, asked_at = self._next_seq(), time.monotonic()
        self._publish_command({"print": {**question, "sequence_id": number}})
        while time.monotonic() - asked_at < self._ANSWER_WAIT_S:
            with self._state_lock:
                came_at, _, _, answer = self.__dict__.get("_command_answers", {}).get(number, (0.0, "", "", {}))
            if came_at >= asked_at and answer.get("command") == question["command"]:
                return answer
            time.sleep(0.05)
        return None

    def keeps_a_hotend_rack(self) -> bool:
        """Whether this model has one nozzle fixed on the left and a rack of hotends for the right."""
        from kiln.printers.bambu_nozzle_plan import MODELS

        return (model_of_serial(self._serial) or self._printer_model) in MODELS

    def _has_a_nozzle_on_each_side(self) -> bool:
        """Whether this model prints from a nozzle on its left and one on its right: a unit of its AMS can feed
        one of them alone."""
        from kiln.printers.bambu_nozzle_plan import FIXED_PAIR

        return self.keeps_a_hotend_rack() or (model_of_serial(self._serial) or self._printer_model) in FIXED_PAIR

    def _own_tool_box(self) -> _ToolBox | None:
        """The unit whose slots each feed a tool of their own, on a printer Kiln starts prints in several
        filaments on; ``None`` on any other."""
        from kiln.several_filaments import box_of

        return box_of(model_of_serial(self._serial) or self._printer_model)

    def _starts_several_filaments(self) -> bool:
        """Whether Kiln starts prints in several filaments on this printer's own tool slots."""
        return self._own_tool_box() is not None

    def _prints_that_need_it(self) -> str:
        return "from the right nozzle" if self.keeps_a_hotend_rack() else super()._prints_that_need_it()

    def _requires_tool_slot_approval(self, file_name: str, plate: int, kwargs: dict[str, Any]) -> bool:
        if self.keeps_a_hotend_rack():
            return self._prints_from_the_rack(file_name, plate, kwargs) is not False
        return self._prints_several_filaments(file_name, plate, kwargs) is not False

    def _prints_several_filaments(self, file_name: str, plate: int, kwargs: dict[str, Any]) -> bool | None:
        """Whether this start prints from two or more of this printer's tool slots; ``None`` when
        Kiln has no copy of the file on this computer or cannot read its plate."""
        if not self._starts_several_filaments() or not file_name.lower().endswith(".3mf"):
            return False
        from kiln.printers.print_gate import _filaments_printed_with, _resolve_local_job

        path = _resolve_local_job(file_name, kwargs)
        mapping = kwargs.get("ams_mapping")
        if isinstance(mapping, list) and sum(tray != -1 for tray in mapping) >= 2:
            return True
        if path is None:
            return None
        try:
            if len(_filaments_printed_with(path, plate)) >= 2:
                return True
            count = self.filament_count_3mf(path, plate)
        except Exception:
            logger.debug("the print's filaments could not be counted", exc_info=True)
            return None
        if count is None or count < 1:
            return None
        return count >= 2

    def tool_slot_approval(self, path: str, plate: int, mapping: list[int] | None) -> dict[str, Any] | None:
        """The exact sliced plate and spool choices to show in the approval."""
        from kiln.resume_provenance import file_sha256
        from kiln.several_filaments import approval_slots

        if self._prints_from_the_rack(path, plate, {}) is True:
            return self._rack_approval(path, plate, mapping)
        if not self._starts_several_filaments() or not path.lower().endswith(".3mf"):
            return None
        digest = file_sha256(path)
        if not digest:
            return None
        with self._state_lock:
            reading, why = self._fresh_tool_slots_locked()
        if why:
            return None
        decision = self._slots_for_several(os.path.basename(path), path, plate, mapping, None, reading)
        if decision.refused or not decision.mapping:
            return None
        slots = approval_slots(decision.mapping, reading)
        if len(slots) < 2 or file_sha256(path) != digest:
            return None
        return {"sha256": digest, "plate": plate, "slots": slots}

    def _starts_with_nobody_asked(self) -> bool:
        """Whether a permission with an end can start prints in several filaments here, by the serial number's model."""
        from kiln.several_filaments import FINISHED_ON

        return model_of_serial(self._serial) in FINISHED_ON and not self.keeps_a_hotend_rack()

    def _slots_with_nobody_asked(self, path: str, plate: int, mapping: Any = None) -> tuple[dict[str, Any] | None, str]:
        """``(binding, why)``: the plate and spools a start in several filaments may go ahead on under a
        permission with an end, on the pick Kiln's servers make for the slots as they are now; or ``None`` and
        the reason the person is asked (``""`` on a model whose prints are asked about each time).  The model
        is the one the serial number names.  A *mapping* handed in only counts when it is that same pick."""
        from kiln import _pro_spool_pick_bridge
        from kiln.resume_provenance import file_sha256
        from kiln.several_filaments import approval_slots, color_sources, job_of_file, pick_refusal

        if not self._starts_with_nobody_asked():
            return None, ""
        digest, job = file_sha256(path), job_of_file(path, plate)
        if not digest or job is None:
            return None, "Kiln could not read which colors it prints in"
        with self._state_lock:
            reading, why = self._fresh_tool_slots_locked()
        if why:
            return None, why
        picked, why = _pro_spool_pick_bridge.pick(
            job, color_sources(path, plate), model_of_serial(self._serial) or "", reading,
        )
        if picked is None:
            return None, why
        if why := pick_refusal(job, picked, reading):
            return None, why
        if mapping and list(mapping) != picked:
            return None, "this start names other slots than the ones picked for it"
        slots = approval_slots(picked, reading)
        if len(slots) < 2 or file_sha256(path) != digest:
            return None, "Kiln could not match its colors to the loaded spools"
        return {"sha256": digest, "plate": plate, "slots": slots, "nobody_asked": True}, ""

    def _rack_approval(self, path: str, plate: int, mapping: list[int] | None) -> dict[str, Any] | None:
        """The same for a print from the rack, with the hotend the printer gives each filament."""
        from kiln.printers.bambu_nozzle_plan import settled_start
        from kiln.resume_provenance import file_sha256

        digest = file_sha256(path)
        start = settled_start(self, os.path.basename(path), path, plate, mapping)
        if not digest or start.refused is not None or file_sha256(path) != digest:
            return None
        return {
            "sha256": digest, "plate": plate, "slots": start.slots, "mapping": start.mapping, "hotends": start.hotends,
        }

    def _fresh_tool_slots_locked(self) -> tuple[dict[str, Any], str]:
        """Read the separately numbered slots and tools from the current report."""
        from kiln.several_filaments import ANOTHER_UNIT

        budget = min(self._cadence.stale_after_seconds(), STALE_STATE_WARN_AGE)
        ages = [self._field_age_locked(key) for key in ("ams_slots", "rack_tools")]
        if any(age is None or age > budget for age in ages):
            return {}, "the printer has not supplied a fresh report of its filament slots and tools"
        box = self._own_tool_box()
        if box is None:
            return {}, "the printer did not report a complete list of its filament slots"
        units = _raw_units(self._last_status)
        if len(units) > 1:
            return {}, ANOTHER_UNIT[box.kind]
        incomplete = f"the printer did not report a complete list of its {box.label} slots"
        if not units or not isinstance(units[0], dict):
            return {}, incomplete
        unit = units[0]
        trays = unit.get("tray")
        if _unit_kind(unit.get("id"), unit.get("info")) != box.kind or not isinstance(trays, list):
            return {}, incomplete
        ids = [_int_or_none(tray.get("id")) for tray in trays if isinstance(tray, dict)]
        if (
            len(ids) != len(trays)
            or None in ids
            or len(set(ids)) != len(ids)
            or not box.prints_from.issubset(ids)
            or not _rack_hotends(self._last_status)
            or any(
                ("tray_type" not in tray or "tray_color" not in tray)
                and not _said_empty(self._last_status, box, slot)
                for slot, tray in zip(ids, trays, strict=True)
            )
        ):
            return {}, f"{incomplete} and tools"
        return self._read_ams_status(self._last_status), ""

    @staticmethod
    def _tool_slots_report_refusal(name: str, why: str, *, remedy: str = "", code: str = "") -> CodedPrintResult:
        from kiln.several_filaments import ANOTHER_UNIT, ANOTHER_UNIT_REMEDY, SLOT_CODE

        remedy = remedy or (ANOTHER_UNIT_REMEDY if why in ANOTHER_UNIT.values() else (
            "Check the loaded spools on the printer, ask Kiln for the printer's status, then ask to start it again."
        ))
        return CodedPrintResult(
            success=False, refused_before_send=True, code=code or SLOT_CODE,
            message=f"Kiln did not start {name}: {why}. Nothing was sent to the printer. {remedy}",
        )

    @classmethod
    def _approval_refusal(cls, name: str, why: str) -> CodedPrintResult:
        from kiln.cli_command import kiln_command
        from kiln.print_signoff import ASKED_ON_THE_PHONE, relayed_start
        from kiln.several_filaments import APPROVAL_CODE

        return cls._tool_slots_report_refusal(name, why, code=APPROVAL_CODE, remedy=ASKED_ON_THE_PHONE if relayed_start() else (
            f"Ask Kiln to start this file, or run `{kiln_command('print', name)}` in a terminal: Kiln shows the "
            "sliced plate and the spools it prints from and asks again."
        ))

    def _tool_slot_hold(self, file_name: str, plate: int, kwargs: dict[str, Any]) -> PrintResult | None:
        """The refusal for this start in several filaments that does not depend on the approval: the
        file, the printer's slots and tools, and the printer's own state.  ``None`` when none applies."""
        from kiln.printers.print_gate import _resolve_local_job
        from kiln.several_filaments import ANOTHER_UNIT, NOT_YET_CODE, job_of_file

        name = os.path.basename(file_name)
        local = _resolve_local_job(file_name, kwargs)
        if self.keeps_a_hotend_rack():
            resume = bool(kwargs.get("resume_from_paused")) or is_resume_mode_3mf(name)
            held = self._rack_hold(name, local, plate, use_ams=kwargs.get("use_ams"), resume=resume)
            with self._state_lock:
                status = dict(self._last_status)
            return self._printer_hold_refusal(name, status) if held is None else CodedPrintResult(
                success=False, message=held["reason"], refused_before_send=True, code=held["code"],
            )
        if local is None:
            return self._tool_slots_report_refusal(
                name, "Kiln has no copy of this file on this computer, so it cannot tell which filaments it "
                "prints with or which slot feeds each", code=NOT_YET_CODE,
                remedy="Send the file again through Kiln, or slice it again through Kiln, then start it.",
            )
        with self._state_lock:
            units = _raw_units(self._last_status)
        box = self._own_tool_box()
        if len(units) > 1 and box is not None:
            return self._tool_slots_report_refusal(name, ANOTHER_UNIT[box.kind], code=NOT_YET_CODE)
        known = {box.kind} if box is not None else set(_TOOL_BOXES)
        if any(
            not isinstance(unit, dict) or _unit_kind(_int_or_none(unit.get("id")), unit.get("info")) not in known
            for unit in units
        ):
            return self._tool_slots_report_refusal(
                name, "it prints in more than one filament, and the printer reports a filament unit Kiln does not "
                "know; with it attached, Kiln starts prints in one filament only for now", code=NOT_YET_CODE,
                remedy="Start it from the printer's own screen, where you choose the slots.",
            )
        mapping, use_ams = kwargs.get("ams_mapping"), kwargs.get("use_ams")
        if use_ams is not False and self.filament_count_3mf(local, plate) is None:
            return self._tool_slots_report_refusal(
                name, f"plate {plate}'s record could not be read, so Kiln cannot tell which filaments it uses or "
                "which slot feeds each", code=NOT_YET_CODE,
                remedy="Slice it again through Kiln and start the new file, or start it from the printer's own screen.",
            )
        if use_ams is False or job_of_file(local, plate) is None:
            early = self._slots_for_several(name, local, plate, mapping, use_ams, {})
            return CodedPrintResult(success=False, message=early.message, refused_before_send=True, code=early.code)
        with self._state_lock:
            reading, why = self._fresh_tool_slots_locked()
            status = dict(self._last_status)
        if why:
            return self._tool_slots_report_refusal(name, why)
        decision = self._slots_for_several(name, local, plate, mapping, use_ams, reading)
        if decision.refused:
            return CodedPrintResult(
                success=False, message=decision.message, refused_before_send=True, code=decision.code,
            )
        return self._printer_hold_refusal(name, status)

    @classmethod
    def _printer_hold_refusal(cls, name: str, status: dict[str, Any]) -> CodedPrintResult | None:
        """The printer's own state that keeps a start in several filaments from being sent."""
        from kiln.several_filaments import PRINTER_HOLD_CODE

        held = cls._tool_slot_start_hold(status)
        if not held:
            return None
        why, remedy = held
        return cls._tool_slots_report_refusal(name, why, code=PRINTER_HOLD_CODE, remedy=remedy)

    @staticmethod
    def _one_tool_refusal(
        name: str, chosen: Any, box: _ToolBox, local_path: Any, plate_number: int,
    ) -> CodedPrintResult | None:
        """Why a print in one filament does not start from the slot *chosen*, by the tool that slot feeds."""
        from kiln.several_filaments import SLOT_CODE, other_filament, tools_of_file, wrong_tool

        tools = tools_of_file(local_path, plate_number) if isinstance(local_path, str) else {}
        why = wrong_tool(chosen, box, next(iter(tools.values()), None)) or other_filament(chosen)
        if not why:
            return None
        return CodedPrintResult(
            success=False, refused_before_send=True, code=SLOT_CODE,
            message=f"Kiln did not start {name}: {why} Then start it again. Nothing was sent to the printer.",
        )

    def _slots_for_several(
        self, name: str, local_path: Any, plate_number: int, mapping: Any, use_ams: Any, reading: dict[str, Any],
    ) -> Any:
        """Where each filament of the file prints from (:func:`kiln.several_filaments.decide`),
        for the slots *mapping* names or, with none named, the ones its colors match.
        A print whose file or slots cannot be read is refused."""
        from kiln import several_filaments

        if use_ams is False:
            return several_filaments.Decision(code=several_filaments.NOT_YET_CODE, message=(
                f"Kiln did not start {name}: it prints in several colors, and this start was told not to use the "
                "printer's filament slots, which are the only feed its tools have. Start it again without that."
            ))
        job = several_filaments.job_of_file(local_path if isinstance(local_path, str) else None, plate_number)
        if job is None:
            return several_filaments.Decision(code=several_filaments.NOT_YET_CODE, message=(
                f"Kiln did not start {name}: it prints in several colors, and Kiln could not read which ones from "
                "a copy on this computer, so it can't tell which slot feeds each. Slice it again through Kiln, or "
                "send the file again, then start it."
            ))
        return several_filaments.decide(
            job, reading, mapping=mapping if isinstance(mapping, list) and mapping else None, name=name,
        )

    def _send_tool_slot_start(
        self, name: str, local_path: str, plate: int, command: dict[str, Any], *, rack: bool = False,
    ) -> tuple[PrintResult | None, float]:
        """Check the approved bytes and the current machine before publishing once.  A print from the *rack* is
        sent with the hotends the printer names when it is asked here, and only when they are the ones approved."""
        from kiln.emergency_start import start_refusal as _stopped
        from kiln.print_signoff import starting_tool_slot_approval
        from kiln.printers.bambu_nozzle_plan import fitted_hotends, settled_start, slot_pairs
        from kiln.resume_provenance import sent_sha256
        from kiln.several_filaments import approval_slots, decide, job_of_file, pick_refusal, spools_named

        approval = starting_tool_slot_approval()
        if not approval:
            return self._approval_refusal(name, "the approval for this file, plate and slots could not be read"), 0
        if plate != approval.get("plate"):
            return self._approval_refusal(name, "the plate number is not the one that was approved"), 0

        job = job_of_file(local_path, plate)
        sha, md5 = hashlib.sha256(), hashlib.md5()
        try:
            with open(local_path, "rb") as source:
                for chunk in iter(lambda: source.read(65536), b""):
                    sha.update(chunk)
                    md5.update(chunk)
        except OSError:
            return self._approval_refusal(name, "the approved file could not be read on this computer"), 0
        if job is None or sha.hexdigest() != approval.get("sha256") or sent_sha256(self, name) != sha.hexdigest():
            return self._approval_refusal(name, "the file is not the one that was approved and sent to the printer"), 0

        def stop_pressed() -> CodedPrintResult | None:
            said = _stopped(self)
            return said and CodedPrintResult(
                success=False, message=said["reason"], code=said["code"], refused_before_send=True,
            )

        if held := stop_pressed():
            return held, 0
        start = None
        if rack:
            start = settled_start(
                self, name, local_path, plate, command["ams_mapping"], calibrate=command["flow_cali"],
            )
            if start.refused is not None:
                return CodedPrintResult(
                    success=False, message=start.refused["reason"], code=start.refused["code"], refused_before_send=True,
                ), 0
            if start.hotends != approval.get("hotends"):
                return self._approval_refusal(name, "the printer would print it from another nozzle than was approved"), 0
            command.update(
                ams_mapping=start.mapping, ams_mapping2=start.pairs, nozzle_mapping=start.nozzles,
                nozzle_offset_cali=start.offset_check,
            )

        client = self._ensure_mqtt()
        # The printer can take seconds to answer or to connect, and a stop pressed meanwhile holds this start too.
        if held := stop_pressed():
            return held, 0
        with self._state_lock:
            if start is None:
                reading, why = self._fresh_tool_slots_locked()
            else:
                same = self._lists_fresh_locked() and fitted_hotends(self._last_status) == start.fitted
                reading = self._read_ams_status(self._last_status)
                why = "" if same else "the nozzles on the printer changed while Kiln was starting it"
            if why:
                return self._tool_slots_report_refusal(name, why), 0
            status = self._last_status
            age = self._gcode_state_age_locked()
            if (
                not self._mqtt_connected.is_set() or client is not self._mqtt_client
                or not client.is_connected() or age is None or age > STALE_STATE_WARN_AGE
            ):
                return self._tool_slots_report_refusal(
                    name, "the printer has not reported its current state",
                    remedy="Check that the printer is on and connected, then ask to start it again.",
                ), 0
            if self._gcode_state_time <= self._tool_slot_start_sent_at:
                return self._tool_slots_report_refusal(
                    name, "the previous start is unconfirmed",
                    remedy="Look at the printer's screen: if it is preparing or printing, that start went through.",
                ), 0
            if held := self._printer_hold_refusal(name, status):
                return held, 0
            mapping = command["ams_mapping"]
            if start is None:
                decision = decide(job, reading, mapping=mapping, name=name)
                if decision.refused:
                    return CodedPrintResult(
                        success=False, message=decision.message, refused_before_send=True, code=decision.code,
                    ), 0
                if approval.get("nobody_asked") is True and pick_refusal(job, mapping, reading):
                    return self._approval_refusal(name, "the loaded filament slots changed as it was starting"), 0
                names, pairs = decision.names, _mapping_pairs(mapping, reading)
            else:
                names, pairs = spools_named(mapping, reading), slot_pairs(mapping, reading)
            if approval_slots(mapping, reading) != approval.get("slots") or pairs != command["ams_mapping2"]:
                return self._approval_refusal(name, "the loaded filament slots changed after approval"), 0
            command["md5"] = md5.hexdigest()
            sent_at = time.monotonic()
            previous = self._tool_slot_start_sent_at, self._slots_asked
            self._tool_slot_start_sent_at = sent_at
            self._slots_asked = SlotsAsked(name, sent_at, command["ams_mapping2"], names)
            if start is not None:
                self._slots_asked.nozzles = start.right_places
                self._slots_asked.layer_before = _int_or_none(status.get("layer_num")) or 0
            try:
                self._publish_command({"print": command}, client=client)
            except Exception as exc:  # the publish may have written to the socket
                if getattr(exc, "nothing_sent", False):
                    self._tool_slot_start_sent_at, self._slots_asked = previous
                    raise
                return self._unconfirmed_tool_slot_start(name), sent_at
        return None, sent_at

    @staticmethod
    def _tool_slot_start_hold(status: dict[str, Any]) -> tuple[str, str] | None:
        error = _int_or_none(status.get("print_error"))
        pause = pause_named_by(error)
        hms = status.get("hms")
        if isinstance(hms, list):
            for item in hms:
                if not isinstance(item, dict):
                    continue
                attr, code = _int_or_none(item.get("attr")), _int_or_none(item.get("code"))
                if attr is not None and code is not None:
                    fault_pause = pause_named_by(f"{attr:08X}{code:08X}")
                    if fault_pause is not None and fault_pause.kind == "door":
                        pause = fault_pause
        if (pause is not None and pause.kind == "door") or error == 0x0300404B:
            return (
                "the printer reports that its front door or top cover is open",
                "Close the front door and the top cover, then ask to start it again.",
            )
        if error is None:
            return (
                "the printer's report does not say whether it has a fault",
                "Look at the printer's screen; once it shows no error, ask to start it again.",
            )
        if stopped_by_a_fault(hms, error):
            return (
                f"the printer reports a fault that stops printing (error {format_error_code(error)})" if error else
                "the printer reports a fault that stops printing",
                "Read and clear the error on the printer's screen, then ask to start it again.",
            )
        if names_a_cancel(error) and not only_a_cancel(error, hms):
            return (
                "Kiln could not read the printer's list of faults",
                "Look at the printer's screen; once it shows no error, ask to start it again.",
            )
        state = str(status.get("gcode_state", "")).lower()
        if state in {"idle", "finish"} or (state == "failed" and (error == 0 or names_a_cancel(error))):
            return None
        if state == "failed":
            return (
                f"the printer's last print stopped with error {format_error_code(error)}, and the printer still shows it",
                "Read and clear the error on the printer's screen, then ask to start it again.",
            )
        if state == "pause":
            return (
                "the printer has a paused print",
                "Resume or stop that print on the printer's screen, then ask to start this one again.",
            )
        if state in {"running", "prepare", "slicing"}:
            return (
                "the printer is busy with another print",
                "Wait until that print finishes or is stopped, then ask to start this one again.",
            )
        return (
            "the printer's report does not say that it is ready for a new print",
            "Look at the printer's screen; once it shows it is ready, ask to start it again.",
        )

    @staticmethod
    def _unconfirmed_tool_slot_start(name: str) -> PrintResult:
        from kiln.print_signoff import note_start_step_ended

        note_start_step_ended(nothing_left=False, unanswered=True)
        return CodedPrintResult(
            success=True, code="TOOL_SLOT_START_UNCONFIRMED",
            message=f"The start of {name} is unconfirmed. Check the printer's screen now. Do not resend the start.",
        )

    def _start_print_impl(self, file_name: str, **kwargs: Any) -> PrintResult:
        """Begin printing a file on the Bambu printer."""
        basename = os.path.basename(file_name)
        self._slots_sent = None

        from kiln.printers.print_gate import printed_plate_number

        held = self.rack_side_hold(
            basename, kwargs.get("local_file_path"), printed_plate_number(kwargs),
            resume=bool(kwargs.get("resume_from_paused")) or is_resume_mode_3mf(basename),
        )
        if held is not None:
            return CodedPrintResult(
                success=False, message=held["reason"], refused_before_send=True, code=held["code"],
            )

        command_sent_at = time.monotonic()

        with self._state_lock:
            already_active = str(self._last_status.get("gcode_state", "")).lower() in _PRINT_ACTIVE_STATES

        warnings: list[str] = []
        #: For a print in several filaments: where each color prints from, and what its start looks like.
        several_said = ""

        if basename.lower().endswith(".3mf"):
            # The same resolution the start gate checked: the plate asked
            # for is the plate whose file was read.
            plate_num = printed_plate_number(kwargs)
            ams_mapping = kwargs.get("ams_mapping")
            use_ams = kwargs.get("use_ams", False)

            strict_start = self._requires_tool_slot_approval(basename, plate_num, kwargs)
            #: A print from the rack: it feeds from the slots that were approved.
            rack = strict_start and self.keeps_a_hotend_rack()
            if rack:
                from kiln.print_signoff import starting_tool_slot_approval

                ams_mapping, use_ams = (starting_tool_slot_approval() or {}).get("mapping"), True
                if not ams_mapping:
                    return self._approval_refusal(basename, (
                        "nobody has approved this sliced plate with the spools and the nozzles it prints from"
                    ))
            local_path = kwargs.get("local_file_path")
            file_md5 = ""
            if not strict_start and local_path and os.path.isfile(local_path):
                file_md5 = self._compute_file_md5(local_path)

            declared: int | None = None
            if local_path and os.path.isfile(local_path):
                declared = self.filament_count_3mf(local_path, plate_num)
                too_short = (
                    ams_mapping is not None
                    and declared is not None
                    and len(ams_mapping) < declared
                )
                if ams_mapping is None or too_short:
                    auto_mapping = self._build_ams_mapping_from_3mf(
                        local_path, plate_num,
                    )
                    if auto_mapping is not None:
                        # A start from separate tool slots is mapped by its slots below.
                        if too_short and not strict_start:
                            logger.warning(
                                "Plate %d declares %d filaments but the "
                                "supplied ams_mapping %s covers %d — using "
                                "the plate's own mapping %s so every color "
                                "reaches its tray.",
                                plate_num, declared, ams_mapping,
                                len(ams_mapping), auto_mapping,
                            )
                            warnings.append(
                                f"This plate uses {declared} filaments; the "
                                f"requested AMS mapping covered only "
                                f"{len(ams_mapping)}. Routed with the file's "
                                f"own mapping {auto_mapping} — pass an "
                                f"ams_mapping with {declared} entries to "
                                f"choose the trays yourself."
                            )
                        ams_mapping = auto_mapping
                        use_ams = True
                        if not strict_start:
                            logger.info(
                                "Auto-detected multi-material in plate %d — "
                                "setting use_ams=True, ams_mapping=%s",
                                plate_num,
                                ams_mapping,
                            )

            if (
                ams_mapping is None
                and "use_ams" not in kwargs
            ):
                # Left to here by _spool_for_the_start: a resume, an approved
                # tool-slot start, a yes stored before spools were kept, a
                # file Kiln has no copy of.
                loaded_trays = self._peek_loaded_ams_trays()
                if loaded_trays and all(tray["tray_id"] is None for tray in loaded_trays):
                    return PrintResult(
                        success=False,
                        message=(
                            f"Kiln did not start {basename}: the filament loaded on this printer is in a "
                            "filament unit of a kind Kiln does not know, so it cannot tell the printer which "
                            "slot to print from, and it did not start the print on a guess. Start it from the "
                            "printer's own screen, where you choose the slot."
                        ),
                        refused_before_send=True,
                    )
                loaded_trays = [tray for tray in loaded_trays or [] if tray["tray_id"] is not None] or loaded_trays
                loaded_trays = self._trays_on_its_side(loaded_trays, local_path, plate_num)
                if loaded_trays:
                    slot_idx = int(loaded_trays[0]["tray_id"])
                    ams_mapping = [slot_idx]
                    use_ams = True
                    logger.info(
                        "Single-filament AMS auto-routing: tray %d (slot %s, %s)",
                        slot_idx,
                        loaded_trays[0].get("name", "?"),
                        loaded_trays[0].get("tray_type", "unknown"),
                    )
                elif loaded_trays is not None:
                    warnings.append(
                        "AMS is attached but no trays report loaded "
                        "filament. Print will use the external-spool "
                        "feed path — if nothing is loaded there the "
                        "print will pause with error 0300-8015."
                    )
                    logger.warning(
                        "Bambu AMS has no loaded trays — routing to external spool"
                    )

            # Fall back to single-filament defaults
            if ams_mapping is None or not isinstance(ams_mapping, list):
                ams_mapping = [0] if use_ams else []

            if (
                use_ams
                and declared is None
                and len(ams_mapping) <= 1
                and not kwargs.get("resume_from_paused")
                and not is_resume_mode_3mf(basename)
            ):
                if not (local_path and os.path.isfile(local_path)) and self._kept_internally(basename):
                    # No fault in the file: Kiln has no copy of it to read.
                    said = (
                        f"Kiln has no copy of {fence(basename)} on this computer to read which filaments it uses: "
                        "the file it was sent from was moved or changed since, or another program sent it, and "
                        "this printer doesn't hand its files back. So Kiln can't tell which AMS tray should feed "
                        "it, and nothing was started. Send it again with `upload_file` and start it, or start it "
                        "from the printer's own screen, where you choose the trays."
                    )
                else:
                    why = (
                        f"plate {plate_num}'s record could not be read" if local_path and os.path.isfile(local_path)
                        else "Kiln has no copy of it here, and the printer did not hand it back"
                    )
                    said = (
                        f"Kiln could not read which filaments {basename} uses ({why}), so it cannot tell which AMS "
                        "tray should feed each one, and it did not start the print on a guess. Start it from the "
                        "printer's own screen, where you choose the trays, or slice it again through Kiln and "
                        "start the new file."
                    )
                return PrintResult(success=False, message=said, refused_before_send=True)

            # One color, from a slot named by its unit and slot as well.
            own_units: dict[str, Any] = {}
            #: The slots of a print in several filaments, where each slot feeds a tool of its own.
            own_tools: Any = None
            with self._state_lock:
                kinds = _unit_kinds(self._last_status)
                tool_rack = _rack_hotends(self._last_status) is not None
            other_units = bool(kinds)
            known_only = _KIND_UNKNOWN not in kinds.values()
            separately_numbered = not rack and (other_units or self._starts_several_filaments())
            if separately_numbered:
                fed = [entry for entry in ams_mapping if entry != -1]
                continues = bool(kwargs.get("resume_from_paused")) or is_resume_mode_3mf(basename)
                several = strict_start or (
                    not continues and ((declared or 0) >= 2 or len(fed) >= 2)
                )
                if several and self._starts_several_filaments():
                    with self._state_lock:
                        reading, why = self._fresh_tool_slots_locked()
                    if why:
                        return self._tool_slots_report_refusal(basename, why)
                    decision = self._slots_for_several(
                        basename, local_path, plate_num, kwargs.get("ams_mapping"), kwargs.get("use_ams"), reading,
                    )
                    if decision.refused:
                        return CodedPrintResult(
                            success=False, message=decision.message, refused_before_send=True, code=decision.code,
                        )
                    if decision.mapping is None:
                        return self._tool_slots_report_refusal(basename, "the slots for the plate could not be matched")
                    ams_mapping, use_ams = decision.mapping, True
                    fed = [entry for entry in ams_mapping if entry != -1]
                    own_tools, warnings = decision, []
                    several = False
                if several:
                    return PrintResult(
                        success=False,
                        message=(
                            f"Kiln did not start {basename}: it prints in more than one filament, and on this "
                            "printer Kiln starts prints in one filament only for now. Start it from the "
                            "printer's own screen"
                            + (", or print a one-filament version through Kiln." if known_only else ".")
                        ),
                        refused_before_send=True,
                    )
                if use_ams and (other_units or own_tools is not None):
                    if own_tools is None:
                        try:
                            reading = self.get_ams_status()
                        except PrinterError:
                            reading = {}
                    pairs = _mapping_pairs(ams_mapping, reading)
                    if pairs is None:
                        listed = [
                            f"{found.tray_id} (slot {found.name})"
                            for found in _reading_slots(reading)
                            if found.loaded and found.tray_id is not None
                        ]
                        have = (
                            f"The loaded slots it reports are tray {', tray '.join(listed)}; name one of those, "
                            "or start it from the printer's own screen, where you choose the slot."
                            if listed else
                            "It reports no loaded slot Kiln can name, so start it from the printer's own screen, "
                            "where you choose the slot."
                        )
                        return PrintResult(
                            success=False,
                            message=(
                                f"Kiln did not start {basename}: the start names tray "
                                f"{', '.join(str(entry) for entry in fed) or 'nothing'}, which is not a slot this "
                                f"printer reports. {have}"
                            ),
                            refused_before_send=True,
                        )
                    box = next((_TOOL_BOXES[kind] for kind in kinds.values() if kind in _TOOL_BOXES), None)
                    if box is not None and self._own_tool_box() not in (None, box):
                        return PrintResult(
                            success=False,
                            message=(
                                f"Kiln did not start {basename}: this printer reports an {box.label}, a filament unit "
                                "Kiln has not printed from on this model, so it did not start the print on a guess. "
                                "Start it from the printer's own screen, where you choose the slot."
                            ),
                            refused_before_send=True,
                        )
                    unproven = next(
                        (
                            pair for pair in pairs
                            if box is not None and kinds.get(pair["ams_id"]) == box.kind
                            and pair["slot_id"] not in box.prints_from
                        ),
                        None,
                    )
                    if unproven is not None:
                        return PrintResult(
                            success=False,
                            message=(
                                f"Kiln did not start {basename}: it would print from slot {unproven['slot_id'] + 1} "
                                f"of the {box.label}, and Kiln has only proven slots {box.numbers} on this unit so "
                                "far, so it did not start the print on a guess. Move the spool to one of those slots "
                                "and start again, or start it from the printer's own screen, where you choose the slot."
                            ),
                            refused_before_send=True,
                        )
                    own_units["ams_mapping2"] = pairs
                    if tool_rack or own_tools is not None:
                        own_units["nozzle_offset_cali"] = _NOZZLE_OFFSET_AUTO
                        chosen = next(
                            (found for found in _reading_slots(reading) if fed and found.tray_id == fed[0]), None
                        )
                        if own_tools is None and chosen is not None and box is not None:
                            refused = self._one_tool_refusal(basename, chosen, box, local_path, plate_num)
                            if refused is not None:
                                return refused
                            if chosen.tray.get("loaded_in_tool") is False:
                                warnings.append(
                                    f"The tool that slot {chosen.name} feeds does not report filament in it yet; "
                                    + ("the printer feeds it in before it prints." if box.feeds_tools else
                                       "the printer may ask for the filament to be pushed in before it prints.")
                                )

            if use_ams and self._has_a_nozzle_on_each_side():
                from kiln.printers.bambu_nozzle_plan import named_by_unit
                from kiln.spool_sides import mapping_refusal, slices_for_either

                with self._state_lock:
                    now = self._read_ams_status(self._last_status)
                other = mapping_refusal(
                    basename, local_path, plate_num, ams_mapping, now, either=slices_for_either(self),
                )
                if other is not None:
                    return CodedPrintResult(
                        success=False, message=other.message, refused_before_send=True, code=other.code,
                    )
                if local_path and not own_units and not self.keeps_a_hotend_rack():
                    own_units, reading = named_by_unit(local_path, plate_num, ams_mapping, now), now

            if use_ams and local_path and os.path.isfile(local_path):
                meta = self._read_3mf_plate_meta(local_path, plate_num)
                if meta is not None:
                    filament_ids = meta.get("filament_ids")
                    if isinstance(filament_ids, list) and filament_ids:
                        max_id = max(filament_ids)
                        if max_id >= len(ams_mapping):
                            msg = (
                                f"ams_mapping has {len(ams_mapping)} "
                                f"entries but the 3MF uses filament ID "
                                f"{max_id} (filament_ids={filament_ids}). "
                                f"Entries beyond the mapping length will "
                                f"default to unexpected AMS trays. The "
                                f"mapping needs at least {max_id + 1} "
                                f"entries (use -1 for unused positions)."
                            )
                            logger.warning("%s", msg)
                            warnings.append(msg)

            if own_tools is not None:
                from kiln.several_filaments import start_up_words

                several_said = (
                    f"Printing {', '.join(own_tools.spools)}. {start_up_words(len(own_tools.spools), self, box)}"
                )
            if local_path and os.path.isfile(local_path):
                filament_issues = self._validate_3mf_filament_ids(local_path, plate_num)
                if filament_issues:
                    return PrintResult(
                        success=False,
                        message=" ".join(filament_issues),
                        refused_before_send=True,
                    )

            if own_tools is not None:
                warnings.extend(own_tools.notes)
            elif use_ams and local_path and os.path.isfile(local_path):
                warnings.extend(
                    self._check_ams_color_mismatch(local_path, plate_num, ams_mapping)
                )

            # Check for printer model mismatch (sliced for wrong printer).
            if local_path and os.path.isfile(local_path):
                warnings.extend(
                    self._check_printer_model_mismatch(
                        local_path, plate_number=plate_num,
                    )
                )

            subtask_name = os.path.splitext(basename)[0]
            job_url = self._build_print_url(basename)

            if not kwargs.get("nozzle_clog_detect", True):
                note = self._skip_nozzle_detection_for_print(kwargs)
                if note:
                    warnings.append(note)

            command = {
                "sequence_id": self._next_seq(),
                "command": "project_file",
                "param": f"Metadata/plate_{plate_num}.gcode",
                "subtask_name": subtask_name,
                # A job in internal storage is named as well as addressed.
                "file": basename if job_url.startswith("brtc://") else "",
                "url": job_url,
                "md5": file_md5,
                "bed_type": str(kwargs.get("bed_type", "auto")),
                "timelapse": bool(kwargs.get("timelapse", False)),
                "bed_leveling": bool(kwargs.get("bed_leveling", True)),
                "flow_cali": bool(kwargs.get("flow_cali", False)),
                "vibration_cali": bool(kwargs.get("vibration_cali", False)),
                "layer_inspect": bool(kwargs.get("layer_inspect", False)),
                "use_ams": bool(use_ams),
                "ams_mapping": ams_mapping,
                **own_units,
                "profile_id": "0",
                "project_id": "0",
                "subtask_id": "0",
                "task_id": "0",
            }
            if own_tools is not None or rack:
                try:
                    refused, command_sent_at = self._send_tool_slot_start(
                        basename, local_path, plate_num, command, rack=rack,
                    )
                except PrinterError:
                    raise
                except Exception:  # noqa: BLE001 -- a final file or safety check did not finish
                    logger.debug("tool-slot start check failed", exc_info=True)
                    return self._approval_refusal(basename, "the final approval or safety check could not finish")
                if refused is not None:
                    return refused
                already_active = False
                if rack:
                    several_said = f"Printing {_listed(self._slots_asked.names.values(), last='and', quoted=False)}."
            else:
                from kiln.several_filaments import spools_named

                with self._state_lock:
                    self._slots_asked = SlotsAsked(
                        basename, time.monotonic(), own_units["ams_mapping2"], spools_named(ams_mapping, reading),
                    ) if own_units and not already_active else None
                self._publish_command({"print": command})
            self._slots_sent = list(command["ams_mapping"]) if command["use_ams"] else []
        else:
            # Raw G-code file
            if file_name.startswith("/"):
                # This is a path on the printer's SD card — always POSIX-style
                path = posixpath.normpath(file_name)
                if not (path.startswith("/sdcard/") or path.startswith("/cache/")):
                    raise never_sent(PrinterError(f"File path must be under /sdcard/ or /cache/, got: {file_name!r}"))
            else:
                if self._last_storage_path == _INTERNAL_STORAGE or (
                    self._last_storage_path is None and self._sends_jobs_to_internal_storage()
                ):
                    return PrintResult(
                        success=False,
                        message=(
                            f"Kiln can't start {fence(basename)} as bare G-code: this printer starts print jobs "
                            "from its internal storage as .3mf files. Wrap it with `wrap_gcode_as_3mf`, upload "
                            "the .gcode.3mf, then start that."
                        ),
                        refused_before_send=True,
                    )
                if self._last_storage_path == _ROOT_STORAGE:
                    return PrintResult(
                        success=False,
                        message=(
                            f"Kiln can't start {fence(basename)} as bare G-code from this printer's top storage "
                            "folder, because it does not know the path the printer reads it from. Wrap it with "
                            "`wrap_gcode_as_3mf`, upload the .gcode.3mf, then start that."
                        ),
                        refused_before_send=True,
                    )
                if self._last_storage_path == f"/{_BAMBU_FTP_URL_DIR}":
                    # P2S — jobs live in cache/, which is where the upload just went
                    path = f"/{_BAMBU_FTP_URL_DIR}/{basename}"
                elif self._last_storage_path == "/sdcard":
                    path = f"/sdcard/{basename}"
                else:
                    path = f"/sdcard/model/{basename}"
            self._slots_asked = None
            self._publish_command(
                {
                    "print": {
                        "sequence_id": self._next_seq(),
                        "command": "gcode_file",
                        "param": path,
                    }
                }
            )

        asked = self._slots_asked
        # Build optional warning suffix from pre-print checks.
        warn_suffix = ""
        if warnings:
            warn_suffix = " WARNING: " + "; ".join(warnings)
        only_warnings = warn_suffix
        if several_said:
            warn_suffix = f" {several_said}{warn_suffix}"

        if not already_active:
            try:
                result_state, error_code = self._wait_for_print_start(
                    sent_at=command_sent_at,
                    **({"expected_job": basename} if several_said else {}),
                )
            except Exception:
                if several_said:
                    return self._unconfirmed_tool_slot_start(basename)
                raise
            if result_state in _PRINT_ACTIVE_STATES and asked is not None:
                result_state, error_code = self._wait_for_slots_taken(
                    asked, result_state, error_code, until_running=bool(several_said),
                )
            if result_state == "failed":
                self._restore_nozzle_detection_now("the print never started")
                return PrintResult(
                    success=False,
                    message=_start_failure_sentence(error_code, device_type=device_type_from_serial(self._serial)),
                )
            if result_state in ("timeout", "not_confirmed") and self._turned_down_since(command_sent_at, *_START_COMMANDS):
                self._restore_nozzle_detection_now("the print never started")
                return CodedPrintResult(
                    success=False,
                    code=CODE_DEVELOPER_MODE_NEEDED,
                    message=_start_failure_sentence(84033543),
                )
            if several_said and result_state in ("timeout", "not_confirmed"):
                return self._unconfirmed_tool_slot_start(basename)
            if result_state in _PRINT_ACTIVE_STATES and asked is not None:
                if asked.said:
                    return CodedPrintResult(
                        success=True, code=SLOTS_DIFFER_CODE,
                        message=f"{asked.said} {basename} is starting and has not printed anything yet. "
                                f"{SLOTS_LEFT}{only_warnings}",
                    )
                if several_said:
                    warn_suffix = (
                        " The printer confirms it took the slots Kiln asked for." if asked.agrees else
                        " The printer hasn't said yet which slots it took; Kiln keeps comparing until the first layer."
                    ) + warn_suffix
            if result_state == "not_confirmed":
                from kiln.print_signoff import note_start_step_ended

                note_start_step_ended(nothing_left=False, unanswered=True)
                return CodedPrintResult(success=False, code=CODE_START_NOT_CONFIRMED, message=START_NOT_CONFIRMED)
            if result_state == "timeout":
                with self._state_lock:
                    current_state = str(self._last_status.get("gcode_state", "unknown")).lower()
                return PrintResult(
                    success=True,
                    message=(
                        f"Print command accepted for {basename}. Printer is "
                        f"preparing (state: {current_state}). Use `printer_status` "
                        f"to monitor — print has not yet confirmed running.{warn_suffix}"
                    ),
                )
            if result_state == "running":
                return PrintResult(
                    success=True,
                    message=f"Started printing {basename}. Printer confirmed running.{warn_suffix}",
                )
            # prepare / slicing / init — accepted but not yet running
            return PrintResult(
                success=True,
                message=(
                    f"Print command accepted for {basename}. Printer is "
                    f"preparing (state: {result_state}). Use `printer_status` "
                    f"to monitor — print has not yet confirmed running.{warn_suffix}"
                ),
            )

        return PrintResult(
            success=True,
            message=f"Started printing {basename}.{warn_suffix}",
        )

    def _turned_down_control(self, control: str) -> PrintResult:
        """The answer to a pause, resume or cancel the printer's command check turned down."""
        return CodedPrintResult(
            success=False,
            code=CODE_DEVELOPER_MODE_NEEDED,
            message=(
                f"The printer turned the {control} down, so nothing changed on it. Use the printer's own screen "
                f"for that now. {takes_commands_only_with_both_switches()}"
            ),
        )

    def cancel_print(self) -> PrintResult:
        """Cancel the currently running print job."""
        self._stop_sent_at = time.monotonic()
        try:
            self._send_print_command("stop")
        except PrinterError as exc:
            if exc.code != CODE_DEVELOPER_MODE_NEEDED:
                raise
            self._stop_sent_at = 0.0  # nothing was stopped, so a fault now is the printer's own
            return self._turned_down_control("cancel")
        try:
            from kiln._pro_cutter_bridge import record_command_cut

            record_command_cut(self.name, "cancel", printer_model=self.declared_printer_model() or None)
        except Exception:  # noqa: BLE001 -- cut bookkeeping never touches a stop
            logger.debug("cutter count recording failed", exc_info=True)
        return PrintResult(success=True, message="Print cancelled.")

    _ESTOP_CONFIRM_TIMEOUT_S: float = 5.0
    _ESTOP_CONFIRM_INTERVAL_S: float = 0.5

    _ESTOP_LANDED: frozenset[PrinterStatus] = frozenset(
        {PrinterStatus.ERROR, PrinterStatus.IDLE, PrinterStatus.CANCELLING}
    )

    def emergency_stop(self) -> PrintResult:
        """Stop the job, cut both heaters, send M112 -- then read back whether it landed."""
        self._stop_sent_at = self._emergency_sent_at = time.monotonic()
        try:
            sent = self._stamp_before_send().at
        except Exception as exc:  # noqa: BLE001 — every command below is still attempted
            logger.error("Bambu emergency stop: no MQTT session before sending: %s", exc)
            sent = time.monotonic()

        commands = (
            ("stop", lambda: self._send_print_command("stop")),
            ("M104 S0 + M140 S0", lambda: self.send_gcode(["M104 S0", "M140 S0"])),
            ("M112", lambda: self.send_gcode(["M112"])),
        )
        not_sent: list[str] = []
        self._sent_mark().in_a_hurry = True
        try:
            for label, send in commands:
                try:
                    send()
                except Exception as exc:  # noqa: BLE001 — one failed publish never blocks the next
                    logger.error("Bambu emergency stop: %s was NOT sent: %s", label, exc)
                    not_sent.append(label)
        finally:
            self._sent_mark().in_a_hurry = False

        if len(not_sent) == len(commands):
            # Nothing left this process, so there is nothing to wait for.
            return PrintResult(
                success=False,
                message=(
                    "Emergency stop NOT sent: none of the stop commands reached the "
                    "printer's connection. Stop it at the machine now, with its own "
                    "screen or its power switch."
                ),
            )

        # Filed the moment the commands are out, before the wait below
        from kiln.auto_record_hook import note_cancel_requested

        note_cancel_requested(self)
        self._request_report_after_stop()
        return self._confirm_emergency_stop(sent, not_sent)

    def _request_report_after_stop(self) -> None:
        """Ask for one full status report, straight after the stop commands."""
        try:
            self._publish_command(
                {"pushing": {"sequence_id": self._next_seq(), "command": "pushall"}}
            )
        except Exception as exc:  # noqa: BLE001 — the read-back decides, not this request
            logger.debug("Bambu emergency stop: status request not sent: %s", exc)
            return
        with self._state_lock:
            self._last_forced_refresh = time.monotonic()

    def _estop_snapshot(self) -> tuple[float, Any, tuple[float, Any], tuple[float, Any]]:
        """When gcode_state was last carried and what it says, plus each heater target as ``(when last carried, value)``."""
        with self._state_lock:
            return (
                self._gcode_state_time,
                self._last_status.get("gcode_state"),
                self._nozzle_setting_locked(),
                (
                    self._field_seen_at.get("bed_target_temper", 0.0),
                    self._last_status.get("bed_target_temper"),
                ),
            )

    def _nozzle_setting_locked(self) -> tuple[float, Any]:
        """``(when last carried, nozzle setting)``; off only when every tool is off."""
        top = self._last_status.get("nozzle_target_temper")
        rack = _tool_on_the_head(self._last_status, running=False)
        if rack is None:
            return self._field_seen_at.get("nozzle_target_temper", 0.0), top
        if rack.hottest is None:
            return 0.0, None
        return self._field_seen_at.get("rack_tools", 0.0), max(rack.hottest[1], _int_or_none(top) or 0)

    @staticmethod
    def _heater_cut_word(reading: tuple[float, Any], sent: float) -> str:
        """``confirmed`` only when a report after *sent* shows the target at 0."""
        seen_at, value = reading
        try:
            cut = seen_at > sent and int(float(value)) == 0
        except (TypeError, ValueError):
            cut = False
        return "confirmed" if cut else "not yet confirmed"

    def _confirm_emergency_stop(self, sent: float, not_sent: list[str]) -> PrintResult:
        """Watch the reports for the stop to land."""
        window = (
            self._ESTOP_CONFIRM_TIMEOUT_S
            if self._confirm_window_s is None
            else max(0.0, self._confirm_window_s)
        )
        unsent = f" Not sent: {', '.join(not_sent)}." if not_sent else ""
        state_at = 0.0
        status = PrinterStatus.UNKNOWN
        try:
            deadline = time.monotonic() + window
            while True:
                state_at, raw_state, nozzle, bed = self._estop_snapshot()
                word = raw_state.lower() if isinstance(raw_state, str) else "unknown"
                status = _STATE_MAP.get(word, PrinterStatus.UNKNOWN)
                if state_at > sent and status in self._ESTOP_LANDED:
                    return PrintResult(
                        success=True,
                        message=(
                            f"Emergency stop confirmed: the printer reports {status.value} "
                            f"{state_at - sent:.1f}s after the stop command. Heater targets: "
                            f"hotend 0 ({self._heater_cut_word(nozzle, sent)}), "
                            f"bed 0 ({self._heater_cut_word(bed, sent)}).{unsent}"
                        ),
                    )
                if self._turned_down_since(sent, "stop"):
                    self._stop_sent_at = 0.0
                    return CodedPrintResult(
                        success=False,
                        code=CODE_DEVELOPER_MODE_NEEDED,
                        message=(
                            "The printer turned the emergency stop down, so Kiln did not stop it. Stop it at the "
                            "machine now, with its own screen or its power switch. "
                            f"{takes_commands_only_with_both_switches()}"
                        ),
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(self._ESTOP_CONFIRM_INTERVAL_S, remaining))
        except Exception:  # noqa: BLE001 — an unreadable report is an unconfirmed stop
            logger.exception("Bambu emergency stop: read-back failed")
            return PrintResult(
                success=False,
                message=(
                    "Emergency stop SENT but NOT confirmed: Kiln could not read the "
                    "printer's state back. Stop it at the machine now, with its own "
                    f"screen or its power switch.{unsent}"
                ),
            )
        if state_at > sent:
            reported = f"the printer still reports {status.value} {window:g}s later"
        else:
            reported = (
                f"the printer has not reported its state in the {window:g}s since "
                f"(its last report said {status.value})"
            )
        return PrintResult(
            success=False,
            message=(
                f"Emergency stop SENT but NOT confirmed: {reported}. Stop it at the "
                f"machine now, with its own screen or its power switch.{unsent}"
            ),
        )

    def clear_error(self) -> PrintResult:
        """Acknowledge a latched ``print_error`` so the next print can start."""
        with self._state_lock:
            subtask_id = str(self._last_status.get("subtask_id") or "0")
            try:
                print_error = int(self._last_status.get("print_error") or 0)
            except (TypeError, ValueError):
                print_error = 0

        self._publish_command(
            {
                "print": {
                    "sequence_id": self._next_seq(),
                    "command": "clean_print_error",
                    "subtask_id": subtask_id,
                    "print_error": print_error,
                }
            }
        )
        return PrintResult(
            success=True,
            message=(
                "Sent the error acknowledgement. Re-read `printer_status` to "
                "confirm. If the printer is still refusing prints, give it a "
                "minute — a fault from cancelling during bed levelling often "
                "clears on its own — and power-cycle only if it persists."
            ),
        )

    def pause_print(self) -> PrintResult:
        """Pause the currently running print job."""
        try:
            self._send_print_command("pause")
        except PrinterError as exc:
            if exc.code != CODE_DEVELOPER_MODE_NEEDED:
                raise
            return self._turned_down_control("pause")
        return PrintResult(success=True, message="Print paused.")

    def _resume_print_impl(self) -> PrintResult:
        """Resume a previously paused print job.

        Refused while the printer reports a tool it could not pick up or put back."""
        with self._state_lock:
            fault = _int_or_none(self._last_status.get("print_error"))
        if (stuck := tool_fault(fault)) is not None and stuck[0] == "not_picked":
            return PrintResult(success=False, message=f"Kiln did not resume the print. {tool_fault_reading(fault)}")
        try:
            self._send_print_command("resume")
        except PrinterError as exc:
            if exc.code != CODE_DEVELOPER_MODE_NEEDED:
                raise
            return self._turned_down_control("resume")
        return PrintResult(success=True, message="Print resumed.")

    # ------------------------------------------------------------------
    # PrinterAdapter -- calibration
    # ------------------------------------------------------------------

    # Bambu calibration option bitmask values.
    _CALIBRATION_OPTIONS: dict[str, int] = {
        "bed_leveling": 2,
        "vibration": 1,
        "flow": 4,  # xcam / first-layer inspection calibration
    }

    def run_calibration(self, *, options: list[str] | None = None) -> PrintResult:
        """Run calibration routines on the Bambu printer via MQTT."""
        if options is None:
            options = ["bed_leveling"]

        # Resolve "all" shortcut.
        if "all" in options:
            bitmask = 7
            description = "full calibration (bed leveling + vibration + flow)"
        else:
            bitmask = 0
            parts: list[str] = []
            for opt in options:
                val = self._CALIBRATION_OPTIONS.get(opt)
                if val is None:
                    valid = ", ".join(sorted(self._CALIBRATION_OPTIONS))
                    return PrintResult(
                        success=False,
                        message=(
                            f"Unknown calibration option {opt!r}. "
                            f"Valid options: {valid}, all"
                        ),
                    )
                bitmask |= val
                parts.append(opt)
            description = " + ".join(parts) + " calibration"

        self._publish_command(
            {
                "print": {
                    "sequence_id": self._next_seq(),
                    "command": "calibration",
                    "option": bitmask,
                }
            }
        )
        return PrintResult(
            success=True,
            message=(
                f"Started {description} on Bambu printer. "
                f"This takes 2-5 minutes. Use `printer_status` to monitor — "
                f"printer will return to idle when complete."
            ),
        )

    # ------------------------------------------------------------------
    # PrinterAdapter -- temperature control
    # ------------------------------------------------------------------

    # : Coarse adapter-side hotend ceiling
    _MAX_HOTEND_C: float = 350.0

    def set_tool_temp(self, target: float) -> CommandVerdict:
        """Set the hotend target temperature via G-code over MQTT."""
        self._validate_temp(target, self._MAX_HOTEND_C, "Hotend")
        want = int(target)
        wire = f"M104 S{want}"
        sent = self._stamp_before_send("nozzle_target_temper")
        self.send_gcode([wire])
        return self._readback_verdict(
            f"Hotend target {want}°C",
            "nozzle_target_temper",
            lambda v: int(float(v)) == want,
            sent=sent,
            wire=wire,
        )

    def set_bed_temp(self, target: float) -> CommandVerdict:
        """Set the heated-bed target temperature via G-code over MQTT."""
        self._validate_temp(target, 130.0, "Bed")
        want = int(target)
        wire = f"M140 S{want}"
        sent = self._stamp_before_send("bed_target_temper")
        self.send_gcode([wire])
        return self._readback_verdict(
            f"Bed target {want}°C",
            "bed_target_temper",
            lambda v: int(float(v)) == want,
            sent=sent,
            wire=wire,
        )

    # ------------------------------------------------------------------
    # Bambu-specific: speed profiles
    # ------------------------------------------------------------------

    def get_speed_profile(self) -> dict[str, Any]:
        """Return the current speed profile level and name."""
        try:
            status = self._get_cached_status()
        except PrinterError:
            return {"level": None, "name": "unknown", "speed_magnitude": None}

        spd_lvl = status.get("spd_lvl")
        spd_mag = status.get("spd_mag")
        level: int | None = None
        if spd_lvl is not None:
            with contextlib.suppress(TypeError, ValueError):
                level = int(spd_lvl)
        name = _SPEED_PROFILE_NAMES.get(level, "unknown") if level else "unknown"
        return {"level": level, "name": name, "speed_magnitude": spd_mag}

    def set_speed_profile(self, profile: str) -> CommandVerdict:
        """Set the printer speed profile."""
        key = profile.strip().lower()
        if key not in _SPEED_PROFILES:
            raise PrinterError(
                f"Unknown speed profile {profile!r}. "
                f"Valid profiles: {', '.join(sorted(_SPEED_PROFILES))}"
            )
        level = _SPEED_PROFILES[key]
        sent = self._stamp_before_send("spd_lvl")
        self._publish_command(
            {
                "print": {
                    "sequence_id": self._next_seq(),
                    "command": "print_speed",
                    "param": str(level),
                }
            }
        )
        return self._readback_verdict(
            f"Speed profile {key}",
            "spd_lvl",
            lambda v: int(v) == level,
            sent=sent,
            wire=f"print_speed {level}",
        )

    def publish_print_command(
        self, command: str, params: dict[str, Any] | None = None
    ) -> CommandVerdict:
        """Publish a ``print``-category MQTT command to the printer."""
        inner: dict[str, Any] = dict(params or {})
        inner["sequence_id"] = self._next_seq()
        inner["command"] = str(command)
        self._publish_command({"print": inner})
        return CommandVerdict.accepted_only(
            f"Published print command {command!r} over MQTT. Its effect is "
            "not read back here, so it is not confirmed — read printer_status "
            "to check.",
            corroboration="none",
            sent=str(command),
        )

    # ------------------------------------------------------------------
    # Bambu-specific: skip objects mid-print
    # ------------------------------------------------------------------

    def skip_objects(self, object_ids: list[int]) -> CommandVerdict:
        """Abandon one or more plate objects during a live multi-object print."""
        if not object_ids:
            raise PrinterError("`skip_objects` requires at least one object id.")
        try:
            ids = [int(x) for x in object_ids]
        except (TypeError, ValueError) as exc:
            raise PrinterError("The objects to skip must be given as whole-number ids.") from exc
        sent = self._stamp_before_send("s_obj")
        self._publish_command(
            {
                "print": {
                    "sequence_id": self._next_seq(),
                    "command": "skip_objects",
                    "obj_list": ids,
                }
            }
        )

        def _all_skipped(reported: Any) -> bool:
            if not isinstance(reported, list):
                return False
            seen = {int(x) for x in reported if isinstance(x, (int, str)) and str(x).isdigit()}
            return set(ids) <= seen

        return self._readback_verdict(
            f"Skip object(s) {', '.join(str(i) for i in ids)}",
            "s_obj",
            _all_skipped,
            sent=sent,
            wire=f"skip_objects {ids}",
        )

    # ------------------------------------------------------------------
    # Bambu-specific: LED control
    # ------------------------------------------------------------------

    def set_light(self, node: str, mode: str) -> CommandVerdict:
        """Control the printer's LED lights."""
        node_lower = node.strip().lower()
        mode_lower = mode.strip().lower()
        if node_lower not in _VALID_LED_NODES:
            raise PrinterError(
                f"Unknown LED node {node!r}. Valid nodes: {', '.join(sorted(_VALID_LED_NODES))}"
            )
        if mode_lower not in _VALID_LED_MODES:
            raise PrinterError(
                f"Unknown LED mode {mode!r}. Valid modes: {', '.join(sorted(_VALID_LED_MODES))}"
            )
        sent = self._stamp_before_send("lights_report")
        self._publish_command(
            {
                "system": {
                    "sequence_id": self._next_seq(),
                    "command": "ledctrl",
                    "led_node": node_lower,
                    "led_mode": mode_lower,
                }
            }
        )

        def _light_matches(report: Any) -> bool:
            if not isinstance(report, list):
                return False
            return any(
                isinstance(e, dict)
                and str(e.get("node", "")).lower() == node_lower
                and str(e.get("mode", "")).lower() == mode_lower
                for e in report
            )

        return self._readback_verdict(
            f"{node_lower} {mode_lower}",
            "lights_report",
            _light_matches,
            sent=sent,
            wire=f"ledctrl {node_lower}={mode_lower}",
        )

    # ------------------------------------------------------------------
    # Bambu-specific: fan control
    # ------------------------------------------------------------------

    def set_fan(self, node: str, percent: int) -> CommandVerdict:
        """Set the speed of one of the printer's fans."""
        key = node.strip().lower()
        index = _FAN_NODE_TO_INDEX.get(key)
        if index is None:
            valid = ", ".join(sorted(set(_FAN_NODE_TO_INDEX)))
            raise PrinterError(f"Unknown fan node {node!r}. Valid nodes: {valid}")
        try:
            pct = int(percent)
        except (TypeError, ValueError) as exc:
            raise PrinterError("The fan speed must be a whole-number percent from 0 to 100.") from exc
        if not 0 <= pct <= 100:
            raise PrinterError(f"The fan speed must be a percent from 0 to 100, not {pct}.")
        speed = round(pct / 100 * 255)
        wire = f"M106 P{index} S{speed}"
        sent = self._stamp_before_send(_FAN_INDEX_TO_FIELD[index])
        self.send_gcode([wire])
        want_level = round(speed / 255 * 15)
        return self._readback_verdict(
            f"{node.strip().lower()} fan {pct}%",
            _FAN_INDEX_TO_FIELD[index],
            lambda v: abs(int(float(v)) - want_level) <= 1,
            sent=sent,
            wire=wire,
            window_s=_FAN_CONFIRM_WINDOW_S,
        )

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------

    def _spool_for_the_start(self, file_name: str, kwargs: dict[str, Any]) -> Any:
        """The slot a start in one filament is sent from: the one the person
        said yes to, else the one picked for the file."""
        from kiln.print_signoff import starting_spool, starting_tool_slot_approval
        from kiln.registry import stable_machine_fingerprint
        from kiln.spool_pick import for_the_start

        if (
            not file_name.lower().endswith(".3mf") or starting_tool_slot_approval() is not None
            or kwargs.get("resume_from_paused") or is_resume_mode_3mf(file_name)
        ):
            return None
        try:
            status = self._get_cached_status()
        except Exception:  # noqa: BLE001 -- a printer that does not say what is loaded
            logger.debug("loaded spools not read before the start", exc_info=True)
            status = {}
        reading = self._read_ams_status(status) if status.get("ams") else None
        return for_the_start(
            file_name, kwargs, reading, approved=starting_spool(), machine=stable_machine_fingerprint(self) or "",
        )

    def _trays_on_its_side(self, trays: list[dict[str, Any]] | None, path: Any, plate: int) -> list[dict[str, Any]] | None:
        """Those of *trays* that feed a nozzle plate *plate* of the file at *path* prints from; all of them where
        that isn't said, or none does."""
        if not trays or not self._has_a_nozzle_on_each_side():
            return trays
        from kiln.spool_sides import spools_for

        with self._state_lock:
            reading = self._read_ams_status(self._last_status)
        near = {spool.tray_id for spool in spools_for(path, plate, reading).near}
        return [tray for tray in trays if tray["tray_id"] in near] or trays

    def _peek_loaded_ams_trays(self) -> list[dict[str, Any]] | None:
        """Return loaded AMS trays from cached MQTT status."""
        try:
            status = self._get_cached_status()
        except Exception:
            return None

        ams_data = status.get("ams")
        if isinstance(ams_data, dict):
            ams_data = ams_data.get("ams")
        if not isinstance(ams_data, list):
            return None

        return [
            {"slot": slot, "unit": unit_id, "tray_id": tid, "name": name,
             "tray_type": tray.get("tray_type", ""), "tray_color": tray.get("tray_color", "")}
            for unit_id, slot, tid, name, tray in _raw_ams_trays(ams_data)
            if tray.get("tray_type")
        ]

    def active_filament_color(self) -> str | None:
        """The ``#RRGGBB`` of the filament actually loaded, or ``None``."""
        try:
            with self._state_lock:
                status = dict(self._last_status or {})
        except Exception:  # noqa: BLE001 — telemetry never blocks a wrap
            logger.debug("AMS color unavailable", exc_info=True)
            return None
        if not status:
            return None

        ams_data = status.get("ams")
        if isinstance(ams_data, dict):
            ams_data = ams_data.get("ams")
        if not isinstance(ams_data, list):
            return None

        trays: list[dict[str, Any]] = [
            {"slot": tid, "tray_color": tray.get("tray_color", "")}
            for _unit, _slot, tid, _name, tray in _raw_ams_trays(ams_data)
            if tray.get("tray_type")
        ]
        if not trays:
            return None

        active: int | None = None
        ref, _source = _feeding_ref(status)
        if ref is not None:
            if not ref.loaded_tray:
                return None
            active = ref.tray_id

        chosen: dict[str, Any] | None = None
        if active is not None:
            chosen = next(
                (t for t in trays if t.get("slot") == active), None
            )
        if chosen is None:
            # No active tray named
            if len(trays) != 1:
                return None
            chosen = trays[0]

        # Bambu reports RRGGBBAA; the alpha is not ours to carry.
        value = str(chosen.get("tray_color") or "").strip().lstrip("#")
        if len(value) < 6:
            return None
        try:
            int(value[:6], 16)
        except ValueError:
            return None
        return "#" + value[:6].upper()

    def get_ams_status(self) -> dict[str, Any]:
        """Query AMS status: what's loaded in each tray."""
        status = self._get_cached_status()
        ams_data = status.get("ams")

        needs_slots = False
        if self._starts_several_filaments():
            with self._state_lock:
                budget = min(self._cadence.stale_after_seconds(), STALE_STATE_WARN_AGE)
                ages = [self._field_age_locked(key) for key in ("ams_slots", "rack_tools")]
                needs_slots = any(age is None or age > budget for age in ages)
        if not ams_data:
            self._publish_command(
                {"pushing": {"sequence_id": self._next_seq(), "command": "pushall"}}
            )
            time.sleep(min(2.0, self._timeout / 2))
            status = self._get_cached_status()
            ams_data = status.get("ams")
        elif needs_slots:
            # The cached slots stand when the printer cannot be asked for a new report.
            with contextlib.suppress(PrinterError):
                self._publish_command(
                    {"pushing": {"sequence_id": self._next_seq(), "command": "pushall"}}
                )
                time.sleep(min(2.0, self._timeout / 2))
                status = self._get_cached_status()
                ams_data = status.get("ams")

        if not self._fw_modules and not self._fw_modules_requested:
            self._fw_modules_requested = True
            with contextlib.suppress(Exception):
                self._publish_command(
                    {"info": {"sequence_id": self._next_seq(), "command": "get_version"}}
                )
                time.sleep(min(1.5, self._timeout / 2))
        with self._state_lock:
            feeder_age = self._field_age_locked("ams")
            stale_after = self._cadence.stale_after_seconds()
        return self._read_ams_status(status, feeder_age=feeder_age, stale_after=stale_after)

    def _read_ams_status(
        self, status: dict[str, Any], *, feeder_age: float | None = None, stale_after: float | None = None,
    ) -> dict[str, Any]:
        """Describe the slots in one status snapshot without contacting the printer."""
        ams_data = status.get("ams")
        ams_wrapper: dict[str, Any] = {}
        if isinstance(ams_data, dict):
            ams_wrapper = ams_data
            ams_data = ams_data.get("ams")

        result: dict[str, Any] = {
            "ams_exist_bits": (
                ams_wrapper.get("ams_exist_bits")
                or status.get("ams_exist_bits", "0")
            ),
            "tray_exist_bits": (
                ams_wrapper.get("tray_exist_bits")
                or status.get("tray_exist_bits", "0")
            ),
            "tray_now": (
                ams_wrapper.get("tray_now")
                or status.get("tray_now", "255")
            ),
            "units": [],
        }
        for key in (
            "tray_pre",
            "tray_tar",
            "tray_read_done_bits",
            "tray_reading_bits",
            "tray_is_bbl_bits",
            "version",
        ):
            if key in ams_wrapper:
                result[key] = ams_wrapper[key]
            elif key in status:
                result[key] = status[key]
        ref, source = _feeding_ref(status)
        result["feeding"] = _feeding_record(ref, source)
        result["feeding_source"] = source
        activity = _filament_activity(
            status, evidence_age=feeder_age, stale_after=stale_after
        )
        if activity is not None:
            result["filament_activity"] = activity.to_dict()

        if not isinstance(ams_data, list):
            return result

        humidity_known = self._printer_model not in ("bambu_a1", "bambu_a1_mini")

        module_by_unit: dict[int, str] = {}
        for mod in self._fw_modules or []:
            if not isinstance(mod, dict):
                continue
            name = str(mod.get("name", ""))
            if _is_accessory_module(name):
                module_by_unit[int(name.partition("/")[2])] = name

        hotends = {
            _int_or_none(entry.get("addr_id")): entry for entry in _rack_hotends(status) or []
        }
        two_sides = self._has_a_nozzle_on_each_side()
        for unit in ams_data:
            if not isinstance(unit, dict):
                continue
            unit_id = unit.get("id", 0)
            kind = _unit_kind(unit_id, unit.get("info"))
            side = _side_fed(unit.get("info")) if two_sides else None
            zone = _zone_climate(unit)
            humidity = unit.get("humidity", zone.get("humidity"))
            humidity_int: int | None = None
            if humidity is not None:
                with contextlib.suppress(TypeError, ValueError):
                    humidity_int = int(humidity)
            humidity_raw_int: int | None = None
            raw_h = unit.get("humidity_raw", zone.get("humidity_raw"))
            temp_c: float | None = None
            raw_temp = unit.get("temp", zone.get("temp"))
            if raw_temp is not None:
                with contextlib.suppress(TypeError, ValueError):
                    temp_c = float(raw_temp) or None
            if raw_h is not None:
                with contextlib.suppress(TypeError, ValueError):
                    humidity_raw_int = int(raw_h)
            dry_time_int: int | None = None
            raw_dt = unit.get("dry_time")
            if raw_dt is not None:
                with contextlib.suppress(TypeError, ValueError):
                    dry_time_int = int(raw_dt)
            dry_setting = unit.get("dry_setting")

            trays: list[dict[str, Any]] = []
            raw_trays = unit.get("tray")
            if isinstance(raw_trays, list):
                for tray in raw_trays:
                    if not isinstance(tray, dict):
                        continue
                    slot_id = tray.get("id", 0)
                    remain = tray.get("remain")
                    remain_int: int | None = None
                    if remain is not None:
                        with contextlib.suppress(TypeError, ValueError):
                            remain_int = int(remain)
                    nozzle_min: int | None = None
                    nozzle_max: int | None = None
                    bed_t: int | None = None
                    raw_min = tray.get("nozzle_temp_min")
                    raw_max = tray.get("nozzle_temp_max")
                    raw_bed = tray.get("bed_temp")
                    if raw_min is not None:
                        with contextlib.suppress(TypeError, ValueError):
                            nozzle_min = int(raw_min)
                    if raw_max is not None:
                        with contextlib.suppress(TypeError, ValueError):
                            nozzle_max = int(raw_max)
                    if raw_bed is not None:
                        with contextlib.suppress(TypeError, ValueError):
                            bed_t = int(raw_bed)
                    tag_uid = str(tray.get("tag_uid") or "").strip()
                    remaining_grams, remaining_source = _amount_left(tray, remain_int, tag_uid)
                    remaining_known = remaining_source is not None
                    entry: dict[str, Any] = {
                        "slot": slot_id,
                        "tray_type": tray.get("tray_type", ""),
                        "tray_color": tray.get("tray_color", ""),
                        **_spool_fields(tray),
                        "remain": remain_int,
                        "remaining_known": remaining_known,
                        **({"remaining_grams": remaining_grams} if remaining_grams is not None else {}),
                        **({"remaining_source": remaining_source} if remaining_source else {}),
                        "tag_uid": tag_uid,
                        "nozzle_temp_min": nozzle_min,
                        "nozzle_temp_max": nozzle_max,
                        "bed_temp": bed_t,
                    }
                    with contextlib.suppress(TypeError, ValueError):
                        entry["name"] = _slot_name(int(unit_id), int(slot_id), kind)
                        tray_id = _slot_tray_id(int(unit_id), int(slot_id), kind)
                        if tray_id is not None:
                            entry["tray_id"] = tray_id
                        if kind in _TOOL_BOXES:
                            # The tool this slot feeds.
                            hotend = hotends.get(int(slot_id))
                            entry["tool_fitted"] = hotend is not None
                            if hotend is not None:
                                entry["loaded_in_tool"] = _hotend_holds_filament(hotend)
                                if entry["loaded_in_tool"] and _TOOL_BOXES[kind].feeds_tools:
                                    fed = _read_extruder_slot(hotend.get("snow"), kinds={int(unit_id): kind})
                                    if fed is None or (fed.unit, fed.slot) != (int(unit_id), int(slot_id)):
                                        entry["tool_holds_another"] = True
                                made_for = _tool_kind(hotend.get("type"))
                                if made_for is not None:
                                    entry["tool_kind"] = made_for
                                size = _hotend_nozzle_mm(hotend)
                                if size is not None:
                                    entry["tool_nozzle_mm"] = size
                    trays.append(entry)

            unit_out: dict[str, Any] = {
                "unit_id": unit_id,
                "humidity": humidity_int,
                "humidity_known": humidity_known,
                "trays": trays,
            }
            with contextlib.suppress(TypeError, ValueError):
                label = _unit_label(int(unit_id), kind)
                if label:
                    unit_out["name"] = label
            if kind is not None:
                unit_out["kind"] = kind
            if side is not None:
                unit_out["feeds_nozzle"] = _SIDE_NAMES[side]
            if humidity_raw_int is not None:
                unit_out["humidity_raw"] = humidity_raw_int
            if temp_c is not None:
                unit_out["temp_c"] = temp_c
            if dry_time_int is not None:
                unit_out["dry_time"] = dry_time_int
            if isinstance(dry_setting, dict):
                unit_out["dry_setting"] = dry_setting
            if module_by_unit:
                with contextlib.suppress(TypeError, ValueError):
                    mn = module_by_unit.get(int(unit_id))
                    if mn:
                        unit_out["module_name"] = mn
            result["units"].append(unit_out)

        return result

    def get_multi_material_status(self) -> Any:
        """The AMS as a :class:`~kiln.multi_material.MultiMaterialStatus`."""
        from kiln.multi_material import from_bambu_ams

        return from_bambu_ams(self.get_ams_status(), printer_model=self._printer_model)

    def filament_unit_as_reported(self) -> Any:
        """The AMS in the printer's last report, with nothing sent to it."""
        from kiln.multi_material import from_bambu_ams

        with self._state_lock:
            last = dict(self._last_status)
        return from_bambu_ams(self._read_ams_status(last), printer_model=self._printer_model)

    def slots_named_at_start(self) -> list[int] | None:
        """The slots the last start named, unless the printer said it took others."""
        asked = self._slots_asked
        return None if asked is not None and asked.said else self._slots_sent

    def spool_on_the_feed(self) -> dict[str, Any] | None:
        """The spool outside the AMS, when the printer reports exactly one with a plastic set."""
        with self._state_lock:
            outside = self._last_status.get("vir_slot") or [self._last_status.get("vt_tray")]
            held = [said for said in map(from_bambu_tray, outside if isinstance(outside, list) else ()) if said]
        return held[0] if len(held) == 1 else None

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------

    _BAMBU_EXTERNAL_SPOOL_TRAY: int = _EXTERNAL_SPOOL_TRAY
    _BAMBU_NO_TRAY: int = _NO_TRAY
    _FILAMENT_LOAD_WAIT_S: float = 120.0
    _FILAMENT_UNLOAD_WAIT_S: float = 90.0
    _FILAMENT_PURGE_WATCH_S: float = 10.0
    _FILAMENT_WIPE_WATCH_S: float = 45.0


    _SERVED_LINE = (
        "The motion sequence for {model} is served one plan at a time to a signed-in Kiln, "
        "and no plan answered on this install. Sign in, or reconnect to the internet, and try again."
    )
    _JOG_REMEDY = (
        "Use the printer's own screen's jog controls instead, Z UP first, then X and Y, with your "
        "eyes on the plate (the screen's Home button descends the nozzle to the bed and is the "
        "wrong tool with a part on the plate)"
    )
    _WIPE_REMEDY = "Wipe from the printer's own screen, or start a print (its start sequence wipes on the pad)"
    _MOTION_WORDS = {
        "home": ("Homing moves {model}'s head and presses the nozzle onto the plate",
                 "get {model}'s own homing sequence", "won't home {model}"),
        "park": ("Parking moves {model}'s head across the plate to its chute",
                 "get {model}'s own park sequence", "won't park {model}"),
        "wipe": ("A wipe runs {model}'s hot nozzle across its wipe pad",
                 "get {model}'s own wipe sequence", "won't wipe {model}"),
        "purge": ("A purge runs where {model}'s head is unless it parks over the chute first",
                  "get {model}'s own park sequence", "purges in place"),
    }
    _PLAN_MEMO_S: float = 120.0

    def _plan_for(self, verb: str, *, axes: str = "XYZ", on_plate_ok: bool = False) -> dict[str, Any] | None:
        """The plan document for *verb* on this machine, or ``None`` -- memoised briefly."""
        from kiln import _pro_motion_bridge as _bridge

        memo = getattr(self, "_plan_memo", None)
        if memo is None:
            memo = self._plan_memo = {}
        misses = getattr(self, "_plan_misses", None)
        if misses is None:
            misses = self._plan_misses = {}
        key = (verb, axes, bool(on_plate_ok), str(getattr(self, "_printer_model", "") or ""))
        hit = memo.get(key)
        now = time.monotonic()
        if hit is not None:
            ttl = self._PLAN_MEMO_S if hit[1] is not None else 5.0
            if now - hit[0] < ttl:
                return hit[1]
        doc = _bridge.plan_for(self, verb, axes=axes, on_plate_ok=on_plate_ok)
        memo[key] = (now, doc)
        if doc is None:
            try:
                misses[verb] = _bridge.miss_for(self, verb, axes=axes, on_plate_ok=on_plate_ok)
            except Exception:  # noqa: BLE001 -- the why is a courtesy; the refusal stands without it
                misses[verb] = None
        else:
            misses.pop(verb, None)
        return doc

    def _plan_miss(self, verb: str) -> Any | None:
        """Why the last ask for *verb* had no plan, or ``None``."""
        return (getattr(self, "_plan_misses", None) or {}).get(verb)

    def _model_name(self) -> str:
        return self._printer_model or "this printer (no printer_model declared in config.yaml)"

    def _no_plan_sentence(self, verb: str, miss: Any, *, safe_remedy: str = "") -> str:
        """The one served-door sentence for *verb* with no plan: what is on the line, why Kiln can't plan it right now, what it won't do, and the safe way plus the fix."""
        from kiln.served_answer import sentence

        model = self._model_name()
        on_the_line, cannot, wont = self._MOTION_WORDS[verb]
        return sentence(
            miss, feature="servers",
            on_the_line=on_the_line.format(model=model), cannot=cannot.format(model=model),
            wont=wont.format(model=model), safe_remedy=safe_remedy,
        )

    def _no_plan_clause(self, verb: str, miss: Any, *, then: str = "try again") -> str:
        """The same why as a clause after "because", for an answer that has its own sentence (the purge's placement line)."""
        from kiln.served_answer import clause

        model = self._model_name()
        _on_the_line, cannot, _wont = self._MOTION_WORDS[verb]
        return clause(miss, feature="servers", cannot=cannot.format(model=model), then=then)

    def _served_refusal(self, verb: str, doc: dict[str, Any] | None, *, safe_remedy: str | None = None) -> str:
        """The refusal for *verb* when no plan, or a plan that says no, answered."""
        model = self._model_name()
        remedy = self._JOG_REMEDY if safe_remedy is None else safe_remedy
        refusal = (doc or {}).get("refusal") if isinstance(doc, dict) else None
        reason = (refusal or {}).get("message") if isinstance(refusal, dict) else None
        if reason:
            return f"Kiln will not {verb} {model}: {reason.rstrip('. ')}." + (f" {remedy}." if remedy else "")
        miss = self._plan_miss(verb)
        if miss is None:
            return f"Kiln will not {verb} {model}: {self._SERVED_LINE.format(model=model)}" + (f" {remedy}." if remedy else "")
        return self._no_plan_sentence(verb, miss, safe_remedy=remedy)

    def _unsupported(self, exc_cls: type, verb: str, doc: dict[str, Any] | None, *,
                     safe_remedy: str | None = None, tail: str = "") -> Exception:
        """*exc_cls* carrying the refusal sentence, with why beside it for the door's envelope (``why_fields``)."""
        from kiln.served_answer import fields

        exc = exc_cls(self._served_refusal(verb, doc, safe_remedy=safe_remedy) + tail)
        exc.why_fields = fields(self._plan_miss(verb)) if doc is None else {}
        return exc

    def _station_supports(self, station: dict[str, Any] | None, capability: str) -> tuple[bool, str]:
        """Whether this install may drive *capability* on this model, and why not."""
        from kiln import _pro_motion_bridge as _bridge

        answer = _bridge.station_supports(self, station, capability)
        if answer is not None:
            return bool(answer[0]), str(answer[1])
        model = str(getattr(self, "_printer_model", "") or "").strip().lower()
        if not model:
            return super()._station_supports(None, capability)
        verb, axes, consent = {
            "purge": ("purge", "XY", False),
            "wipe": ("wipe", "XY", False),
            "park": ("park", "XY", False),
            "home_z": ("home", "XYZ", False),
            "home_z_on_plate": ("home", "XYZ", True),
        }.get(capability, ("home", "XYZ", False))
        doc = self._plan_for(verb, axes=axes, on_plate_ok=consent)
        if doc is None:
            miss = self._plan_miss(verb)
            if miss is None:
                return False, self._SERVED_LINE.format(model=model)
            if verb == "purge":
                return False, self._no_plan_clause("purge", miss, then="the next purge parks first")
            return False, self._no_plan_sentence(verb, miss, safe_remedy=self._WIPE_REMEDY if verb == "wipe" else self._JOG_REMEDY)
        refusal = doc.get("refusal") if isinstance(doc.get("refusal"), dict) else {}
        if capability == "home_z_on_plate":
            return (bool(doc.get("ok")) and bool(doc.get("z_home_on_plate"))), (
                "" if doc.get("ok") else str(refusal.get("message") or self._SERVED_LINE.format(model=model)))
        if doc.get("ok"):
            return True, ""
        if capability == "home_z" and refusal.get("code") == "PLATE_CLEAR_REQUIRED":
            return False, (f"{model} homes Z by pressing the nozzle onto the plate; that runs only "
                           "with plate_clear on the call, after a person has looked")
        return False, str(refusal.get("message") or self._SERVED_LINE.format(model=model))

    def _purge_placement(self, plan: FilamentOpPlan) -> dict[str, Any]:
        """Where a purge is about to go, from the plan rather than a local record."""
        if plan.printer_paused:
            return super()._purge_placement(plan)
        model = str(getattr(self, "_printer_model", "") or "").strip().lower()
        doc = self._plan_for("purge", axes="XY")
        base = {"status": "in_place", "printer_id": model or None, "position": self._reported_position(), "wiped": None}
        if doc is None:
            miss = self._plan_miss("purge") if model else None
            if miss is not None:
                from kiln.served_answer import fields

                return {**base, "reason": self._no_plan_clause("purge", miss, then="the next purge parks first"),
                        **fields(miss)}
            return {**base, "reason": (self._SERVED_LINE.format(model=model) if model else
                                       "no printer_model is declared in config.yaml, so Kiln cannot ask for a plan").rstrip(". ")}
        if not doc.get("ok"):
            refusal = doc.get("refusal") if isinstance(doc.get("refusal"), dict) else {}
            return {**base, "reason": str(refusal.get("message") or self._SERVED_LINE.format(model=model)).rstrip(". ")}
        plate, clearance, blocked = self._plate_raise_block(doc.get("raise_clearance_mm"))
        if blocked:
            assert clearance is not None
            return {**base, "plate": plate.to_dict(), "reason": (
                f"{plate.describe()}, taller than the {clearance:g} mm raise the travel to "
                "the chute starts with, so the head stayed where it is; clear the plate and "
                f"run `{kiln_command('plate clear')}` to park over the chute again")}
        placement = dict(doc.get("placement") or {})
        placement.setdefault("status", "parked")
        placement.setdefault("printer_id", model)
        return placement

    def _park_for_firmware_routine(self, plan: FilamentOpPlan) -> dict[str, Any]:
        """Park over the chute before the firmware's own change-filament routine."""
        placement = self._purge_placement(plan)
        if placement.get("status") != "parked":
            return placement
        doc = self._plan_for("purge", axes="XY") or {}
        script = doc.get("park_gcode")
        if not isinstance(script, list) or not script:
            return {**placement, "status": "in_place", "wiped": None,
                    "reason": "the served plan carries no park for the firmware's own routine"}
        self.send_gcode([str(line) for line in script])
        placement["after"] = (
            "the firmware's own routine then ran with the head there, so its "
            "purge fell into the chute"
        )
        placement["pre_gcode"] = list(script)
        if isinstance(doc.get("finish"), dict):
            placement["finish"] = dict(doc["finish"])  # the routine leaves the nozzle hot; cool it the machine's way
        return placement

    @staticmethod
    def _tray_now_of(status: dict[str, Any]) -> Any:
        """The feeding tray as the printer's own id, read the one way."""
        return _tray_now_of(status)

    def _ams_tray(self, slot: int) -> dict[str, Any] | None:
        """The tray dict ``get_ams_status`` reports for the printer's tray id *slot*."""
        try:
            reading = self.get_ams_status()
        except PrinterError:
            return None
        return next((found.tray for found in _reading_slots(reading) if found.tray_id == slot), None)

    def _filament_material_window(
        self, material: str | None, slot: int | None
    ) -> tuple[float, float, str] | None:
        """The AMS tray's own ``nozzle_temp_min`` / ``max`` when it has one."""
        tray_slot = slot
        if tray_slot is None:
            with self._state_lock:
                raw_now = self._tray_now_of(self._last_status)
            with contextlib.suppress(TypeError, ValueError):
                now = int(raw_now)
                if now not in (self._BAMBU_EXTERNAL_SPOOL_TRAY, self._BAMBU_NO_TRAY):
                    tray_slot = now
        if tray_slot is not None:
            tray = self._ams_tray(tray_slot)
            if tray is not None:
                lo, hi = tray.get("nozzle_temp_min"), tray.get("nozzle_temp_max")
                if lo is not None and hi is not None and float(hi) >= float(lo) > 0:
                    return (
                        float(lo),
                        float(hi),
                        f"the AMS {_describe_tray_id(tray_slot, reading=self.get_ams_status())} report "
                        f"({tray.get('tray_type') or 'unknown type'})",
                    )
                if not material and tray.get("tray_type"):
                    material = str(tray["tray_type"])
        return super()._filament_material_window(material, slot)

    def _bambu_fault_codes(self, status: dict[str, Any]) -> set[tuple[str, str]]:
        """Every fault the cached status carries, as ``(code, kind)`` pairs."""
        codes: set[tuple[str, str]] = set()
        raw = status.get("print_error")
        with contextlib.suppress(TypeError, ValueError):
            val = int(raw or 0)
            if val:
                codes.add((_hms_group(f"{val:08X}"), "print_error"))
        hms = status.get("hms")
        if isinstance(hms, list):
            for entry in hms:
                if not isinstance(entry, dict):
                    continue
                with contextlib.suppress(TypeError, ValueError):
                    attr = int(entry.get("attr") or 0)
                    code = int(entry.get("code") or 0)
                    if attr or code:
                        codes.add((_hms_group(f"{attr:08X}{code:08X}"), "hms"))
        return codes

    def _snapshot_faults(self) -> set[tuple[str, str]]:
        with self._state_lock:
            return self._bambu_fault_codes(dict(self._last_status))

    def _fault_result(
        self, plan: FilamentOpPlan, codes: set[tuple[str, str]], *, stage: str
    ) -> FilamentOpResult:
        """Report the fault the printer raised, in its own words."""
        ordered = sorted(codes, key=lambda pair: (pair[1] != "hms", pair[0]))
        code, kind = ordered[0]
        fault = read_bambu_fault(code, kind=kind, device_type=device_type_from_serial(self._serial))
        hint = fault.reading
        details: dict[str, Any] = {
            "all_new_faults": [
                {"code": c, "kind": k} for c, k in ordered
            ],
            "code_kind": kind,
            "screen_code": code.replace("_", "-"),
        }
        message = f"The printer raised {code} during the {stage}: {hint}"
        if fault.remedy:
            details["remedy"] = fault.remedy
            message = f"{message} {fault.remedy}"
        device_type = device_type_from_serial(self._serial)
        found = lookup_screen_text(code, device_type=device_type, kind=kind)
        if found is not None:
            details["screen_text"], details["source"] = found
        elif ask_in_flight(device_type):
            coming = (
                f"Bambu's own words for {details['screen_code']} are being fetched "
                "now; printer_status will show them in a few seconds."
            )
            details["screen_text_coming"] = coming
            message = f"{message} {coming}"
        return FilamentOpResult(
            success=False,
            action=plan.action,
            message=message,
            extrusion_verified=False,
            verification_source="bambu_fault_code",
            error_code=code,
            error_hint=hint,
            slot=plan.slot,
            material=plan.material,
            temperature=plan.temperature,
            details=details,
        )

    def _watch_tray_change(
        self,
        plan: FilamentOpPlan,
        *,
        expect_tray: int,
        faults_before: set[str],
        wait_seconds: float,
        stage: str,
    ) -> FilamentOpResult:
        """Watch the push cache until the AMS reports the change or a fault."""
        deadline = time.monotonic() + wait_seconds
        last_now: Any = None
        firmware_target: float | None = None
        while True:
            with self._state_lock:
                status = dict(self._last_status)
            with contextlib.suppress(TypeError, ValueError):
                seen = float(status.get("nozzle_target_temper"))
                if seen > 0 and (firmware_target is None or seen > firmware_target):
                    firmware_target = seen
            override = (
                f" The firmware ran its routine at {firmware_target:g}°C — its own "
                f"flush temperature — not the {plan.temperature:g}°C Kiln validated; "
                "the temperature gate binds what Kiln sends, and the firmware's "
                "change-filament routine overrides it."
                if firmware_target is not None and firmware_target > plan.temperature
                else ""
            )
            extra = {"firmware_hotend_target_c": firmware_target}
            new_faults = self._bambu_fault_codes(status) - faults_before
            if new_faults:
                result = self._fault_result(plan, new_faults, stage=stage)
                result.details.update(extra)
                return result
            raw_now = self._tray_now_of(status)
            with contextlib.suppress(TypeError, ValueError):
                last_now = int(raw_now)
                if last_now == expect_tray:
                    what = (
                        "no tray is feeding the nozzle"
                        if expect_tray == self._BAMBU_NO_TRAY
                        else f"{_describe_tray_id(expect_tray)} is feeding the nozzle"
                    )
                    return FilamentOpResult(
                        success=True,
                        action=plan.action,
                        message=(
                            f"{plan.action.capitalize()} complete: the AMS reports "
                            f"{what} and no fault was raised.{override}"
                        ),
                        extrusion_verified=True,
                        verification_source="ams_tray_now",
                        slot=plan.slot,
                        material=plan.material,
                        temperature=plan.temperature,
                        details={"tray_now": last_now, **extra},
                    )
            if time.monotonic() >= deadline:
                next_read = (
                    f"`ams_status`: `tray_now` == {expect_tray} means the "
                    f"{plan.action} finished; `printer_status`: a non-zero "
                    "`print_error` is the fault it raised."
                )
                return FilamentOpResult(
                    success=False,
                    action=plan.action,
                    message=(
                        f"The {plan.action} command was sent, but within "
                        f"{wait_seconds:g}s the AMS never reported "
                        f"tray {expect_tray} in use (last it showed {last_now!r}) and "
                        "raised no fault. The printer is most likely still "
                        "working through its routine, or it is waiting on the "
                        f"screen. Do not send the {plan.action} again: read "
                        f"{next_read}{override}"
                    ),
                    extrusion_verified=None,
                    verification_source="timeout_no_signal",
                    slot=plan.slot,
                    material=plan.material,
                    temperature=plan.temperature,
                    details={
                        "tray_now": last_now,
                        "waited_seconds": wait_seconds,
                        "next_read": next_read,
                        **extra,
                    },
                )
            time.sleep(1.0)

    def _ams_change_filament(self, target: int, plan: FilamentOpPlan) -> None:
        self._filament_command_sent_at = time.monotonic()
        with self._state_lock:
            raw_cur = self._last_status.get("nozzle_target_temper")
        curr_temp = int(plan.temperature)
        with contextlib.suppress(TypeError, ValueError):
            if raw_cur is not None and int(float(raw_cur)) > 0:
                curr_temp = int(float(raw_cur))
        self._publish_command(
            {
                "print": {
                    "sequence_id": self._next_seq(),
                    "command": "ams_change_filament",
                    "target": int(target),
                    "curr_temp": curr_temp,
                    "tar_temp": int(plan.temperature),
                }
            }
        )

    def _load_filament_impl(self, plan: FilamentOpPlan) -> FilamentOpResult:
        """Feed an AMS tray (or the external spool) to the nozzle."""
        ref = _read_tray_id(plan.slot) if plan.slot is not None else None
        with self._state_lock:
            other_units = bool(_unit_kinds(self._last_status))
        if other_units and plan.slot is not None:
            raise PrinterError(
                "Kiln does not load filament on this printer yet: its filament unit is loaded from the "
                "printer's own screen. Load the slot there, then use `ams_status` to see it."
            )
        if plan.slot is None or (ref is not None and ref.external):
            target = self._BAMBU_EXTERNAL_SPOOL_TRAY
        elif ref is None or not ref.loaded_tray:
            raise PrinterError(
                f"{_describe_tray_id(plan.slot)} is not a tray this printer can load: "
                "a chained unit's trays are 0-15 (unit B starts at 4), an AMS HT is "
                "128-135, and 254 is the external spool. Use `ams_status` to see which "
                "trays exist, or `unload_filament` to unload."
            )
        else:
            target = ref.tray_id
            tray = self._ams_tray(target)
            if tray is None:
                raise PrinterError(
                    f"AMS {_describe_tray_id(target)} is not present in the AMS report. "
                    "Use `ams_status` to see which trays exist."
                )
            if not tray.get("tray_type"):
                raise PrinterError(
                    f"AMS {_describe_tray_id(target)} reports no filament. Put a spool in it "
                    "(or pick a tray that has one) and try again."
                )
        faults_before = self._snapshot_faults()
        placement = self._park_for_firmware_routine(plan)
        self._ams_change_filament(target, plan)
        wait = plan.wait_seconds(self._FILAMENT_LOAD_WAIT_S)
        result = self._watch_tray_change(
            plan,
            expect_tray=target,
            faults_before=faults_before,
            wait_seconds=wait,
            stage="load (the firmware's own feed-and-purge routine)",
        )
        return self._say_where(result, placement)

    def _unload_filament_impl(self, plan: FilamentOpPlan) -> FilamentOpResult:
        faults_before = self._snapshot_faults()
        placement = self._park_for_firmware_routine(plan)
        self._ams_change_filament(self._BAMBU_NO_TRAY, plan)
        wait = plan.wait_seconds(self._FILAMENT_UNLOAD_WAIT_S)
        result = self._watch_tray_change(
            plan,
            expect_tray=self._BAMBU_NO_TRAY,
            faults_before=faults_before,
            wait_seconds=wait,
            stage="unload",
        )
        return self._say_where(result, placement)

    def _say_where(self, result: FilamentOpResult, placement: dict[str, Any]) -> FilamentOpResult:
        """Every answer says where the head was when the plastic moved."""
        placement = dict(placement)
        finish = placement.pop("finish", None)
        if isinstance(finish, dict) and finish:
            result.details["finish"] = finish
        result.details["purge_station"] = placement
        result.message = f"{result.message} {self._placement_sentence(placement)}"
        return result

    def _watch_for_purge_fault(
        self, plan: FilamentOpPlan, faults_before: set[tuple[str, str]], *, watch: float, stage: str
    ) -> FilamentOpResult | None:
        """A fault raised inside *watch* seconds, as a result, or ``None``."""
        deadline = time.monotonic() + watch
        while True:
            new_faults = self._snapshot_faults() - faults_before
            if new_faults:
                return self._fault_result(plan, new_faults, stage=stage)
            if time.monotonic() >= deadline:
                return None
            time.sleep(1.0)

    def _purge_filament_impl(self, plan: FilamentOpPlan) -> FilamentOpResult:
        """Clear the nozzle over the chute, watching for a fault."""
        faults_before = self._snapshot_faults()
        placement = self._purge_placement(plan)
        pre: list[str] | None = None
        post: list[str] | None = None
        finish: dict[str, Any] | None = None
        if placement.get("status") == "parked":
            doc = self._plan_for("purge", axes="XY") or {}
            pre = [str(x) for x in (doc.get("pre_gcode") or [])] or None
            post = [str(x) for x in (doc.get("post_gcode") or [])] or None
            finish = doc.get("finish") if isinstance(doc.get("finish"), dict) else None
            if doc.get("after"):
                placement["after"] = str(doc["after"])
            if pre is None:
                placement = {**placement, "status": "in_place", "wiped": None,
                             "reason": "the served plan answered no script for the chute"}
                post = None
        result = self._gcode_filament_move(
            plan,
            signed_length_mm=float(plan.length_mm or DEFAULT_PURGE_LENGTH_MM),
            mechanism="bambu_mqtt_gcode_line",
            pre_gcode=pre,
            post_gcode=post,
            placement=placement,
        )
        from kiln.printers.motion_plan import note_motion_outcome

        ran_plan = pre is not None and placement.get("status") == "parked"
        if not result.success:
            if ran_plan and result.verification_source == "firmware_rejected_move":
                note_motion_outcome(self, "purge", "fault", "rejected")
            return result
        if finish:
            result.details["finish"] = dict(finish)
        watch = plan.wait_seconds(self._FILAMENT_PURGE_WATCH_S)
        fault = self._watch_for_purge_fault(plan, faults_before, watch=watch, stage="purge")
        if fault is not None:
            fault.details["purge_station"] = placement
            if ran_plan:
                note_motion_outcome(self, "purge", "fault", fault.error_code)
            return fault
        if ran_plan:
            note_motion_outcome(self, "purge", "full_run")
        result.verification_source = "no_fault_within_window"
        result.message = (
            f"Hotend at {result.details.get('hotend_reading')}°C; the printer "
            f"accepted a {plan.length_mm:g} mm purge and raised no extrusion "
            f"fault in the {watch:g}s after it. Bambu reports no flow sensor, "
            "so 'no fault' is the strongest thing the printer can say — look "
            f"at the nozzle to confirm a clean stream. {self._placement_sentence(placement)}"
        )
        result.details["fault_watch_seconds"] = watch
        return result

    def _wipe_nozzle_impl(self, plan: FilamentOpPlan) -> FilamentOpResult:
        """Run the model's own wipe-pad pass from its plan, or refuse with the reason."""
        if plan.printer_paused:
            return FilamentOpResult(
                success=False,
                action=plan.action,
                message=(
                    "Not wiping: the print is paused and the head is parked over "
                    "the part. Kiln does not travel mid-print; finish or cancel "
                    "the print first, or wipe from the printer's own screen."
                ),
                extrusion_verified=False,
                verification_source="refused_paused",
                slot=plan.slot,
                material=plan.material,
                temperature=plan.temperature,
                details={"purge_station": self._purge_placement(plan)},
            )
        from kiln.printers import motion_plan as _exec

        doc = self._plan_for("wipe", axes="XY")
        if doc is None or not doc.get("ok"):
            _exec.note_motion_outcome(self, "wipe", "refused", "no_plan")
            raise self._unsupported(FilamentHandlingUnsupported, "wipe", doc, safe_remedy=self._WIPE_REMEDY)
        step = plan.options.get("step")
        plan_only = bool(plan.options.get("plan_only"))
        steps = _exec.wipe_steps_of(doc)
        if (step is not None or plan_only) and not steps:
            raise PrinterError(
                f"The wipe plan for {self._model_name()} describes no steps, so it runs whole or not at all; "
                "call again without step / `plan_only`."
            )
        only = doc.get("step_mode_only") if isinstance(doc.get("step_mode_only"), dict) else None
        if only and step is None and not plan_only:
            _exec.note_motion_outcome(self, "wipe", "refused", "step_mode_only")
            raise FilamentHandlingUnsupported(
                f"Kiln will not run the wipe on {self._model_name()} in one go: "
                f"{str(only.get('reason') or 'the plan runs in step mode only').rstrip('. ')}. "
                "Until then, wipe from the printer's own screen -- its wizard parks first -- or start a print; "
                "its start sequence wipes on the pad."
            )
        contact = (doc.get("details") or {}).get("needs_plate_clear")
        touches = bool(doc.get("z_home_on_plate")) or any(s_.get("touches_plate") for s_ in steps)
        self._plate_gate(
            plan.options, clearance_mm=doc.get("raise_clearance_mm"), action="wipe", allow_plan=False,
            touches_plate=touches, contact=contact if isinstance(contact, str) else None,
            fallback=("Until then, wipe from the printer's own screen -- its wizard parks first -- "
                      "or start a print; its start sequence wipes on the pad."),
        )
        if plan_only:
            return _exec.wipe_plan_only(doc, plan, steps)
        if step is not None:
            result = _exec.run_wipe_step(self, doc, plan, steps, int(step))
            if result.success and result.next_step is None:
                result.details["plate_clear_given"] = touches and plan.options.get("plate_clear") is True
            return result
        faults_before = self._snapshot_faults()
        placement = dict(doc.get("placement") or {"status": "parked", "printer_id": self._printer_model})
        try:
            retract_mm = float(doc.get("end_retract_mm") or 0.0)
            retract_feed = float(doc.get("retract_feed_mm_min") or FILAMENT_FEED_RATE_MM_MIN)
        except (TypeError, ValueError):
            retract_mm, retract_feed = 0.0, FILAMENT_FEED_RATE_MM_MIN
        pre = [str(x) for x in (doc.get("pre_gcode") or [])]
        post = [str(x) for x in (doc.get("post_gcode") or [])]
        if not pre or not post or retract_mm <= 0:
            raise FilamentHandlingUnsupported(
                f"Kiln will not wipe {self._model_name()}: the plan that answered carries no pad pass. "
                "Wipe from the printer's own screen, or start a print -- its start sequence wipes on the pad."
            )
        result = self._gcode_filament_move(
            plan,
            signed_length_mm=-retract_mm,
            feed_mm_min=retract_feed,
            mechanism="bambu_mqtt_gcode_line",
            pre_gcode=pre,
            post_gcode=post,
            placement=placement,
        )
        if not result.success:
            if result.verification_source == "firmware_rejected_move":
                _exec.note_motion_outcome(self, "wipe", "fault", "rejected")
            return result
        watch = plan.wait_seconds(float(doc.get("watch_seconds") or self._FILAMENT_WIPE_WATCH_S))
        fault = self._watch_for_purge_fault(plan, faults_before, watch=watch, stage="wipe")
        if fault is not None:
            fault.details["purge_station"] = placement
            _exec.note_motion_outcome(self, "wipe", "fault", fault.error_code)
            return fault
        _exec.note_motion_outcome(self, "wipe", "full_run")
        result.verification_source = "no_fault_within_window"
        result.details["end_retract_mm"] = retract_mm
        for key, value in (doc.get("details") or {}).items():
            result.details[key] = value
        if isinstance(doc.get("finish"), dict):
            result.details["finish"] = dict(doc["finish"])
        if steps:
            result.steps = steps
        result.details["plate_clear_given"] = touches and plan.options.get("plate_clear") is True
        summary = str(doc.get("summary") or f"Wiped the nozzle on {self._model_name()}'s pad.")
        result.message = (
            f"{summary} Bambu acknowledges none of this and raised no fault in {watch:g}s -- look at the tip."
        )
        result.details["fault_watch_seconds"] = watch
        return result

    def _home_axes_impl(self, axes: str, options: dict[str, Any]) -> HomeResult:
        """Home the way the model's own start sequence does, from its plan; else refuse."""
        from kiln.printers.motion_plan import note_motion_outcome, run_home_plan

        action = str(options.get("_action") or "home")
        consent = options.get("plate_clear") is True
        doc = self._plan_for("home", axes=axes, on_plate_ok=consent)
        if doc is None:
            miss = self._plan_miss("home")
            note_motion_outcome(self, "home", "refused", f"no_plan_{miss.cause}" if miss is not None else "no_plan")
            raise self._unsupported(
                HomingUnsupported, "home", None,
                tail=(" On this family the vendor's own sequence raises the head before it homes, and a "
                      "bare G28 from an unknown height is exactly the move it avoids."),
            )
        if not doc.get("ok"):
            refusal = doc.get("refusal") if isinstance(doc.get("refusal"), dict) else {}
            if refusal.get("code") == "PLATE_CLEAR_REQUIRED":
                self._plate_gate(options, clearance_mm=doc.get("raise_clearance_mm"), action=action, touches_plate=True)
            note_motion_outcome(self, "home", "refused", "no_plan")
            raise self._unsupported(HomingUnsupported, action, doc)
        touches = bool(doc.get("z_home_on_plate")) and "Z" in axes
        detour = self._plate_gate(options, clearance_mm=doc.get("raise_clearance_mm"), action=action, touches_plate=touches)
        return run_home_plan(self, doc, axes=axes, options=options, action=action, steps=detour)

    def _park_head_impl(self, options: dict[str, Any]) -> HomeResult:
        """Raise, home X, travel off the plate edge to the chute -- from the park plan; else refuse."""
        from kiln.printers.motion_plan import note_motion_outcome, run_home_plan

        doc = self._plan_for("park", axes="XY")
        if doc is None or not doc.get("ok"):
            miss = self._plan_miss("park") if doc is None else None
            note_motion_outcome(self, "park", "refused", f"no_plan_{miss.cause}" if miss is not None else "no_plan")
            raise self._unsupported(HomingUnsupported, "park", doc)
        detour = self._plate_gate(options, clearance_mm=doc.get("raise_clearance_mm"), action="park")
        result = run_home_plan(self, doc, axes="XY", options=options, action="park", steps=detour)
        result.action = "park"
        return result

    # ------------------------------------------------------------------
    # PrinterAdapter -- G-code
    # ------------------------------------------------------------------

    def send_gcode(self, commands: list[str]) -> CommandVerdict:
        """Send G-code commands to the Bambu printer via MQTT."""
        script = "\n".join(self._gcode_lines(commands))
        self._publish_command(
            {
                "print": {
                    "sequence_id": self._next_seq(),
                    "command": "gcode_line",
                    "param": script,
                }
            }
        )
        return CommandVerdict.accepted_only(
            f"Sent {len(commands)} G-code line(s) over MQTT. Bambu firmware "
            "does not acknowledge gcode_line and there is no general "
            "read-back, so execution is NOT confirmed — observe the printer "
            "(printer_status, or the machine itself) before building on it.",
            corroboration="none",
            sent=script,
        )

    # ------------------------------------------------------------------
    # PrinterAdapter -- file deletion
    # ------------------------------------------------------------------

    _STORAGE_DIRS: tuple[str, ...] = ("/model", "/sdcard", f"/{_BAMBU_FTP_URL_DIR}")

    _READ_BACK_CAP_BYTES: int = _READ_BACK_CAP

    def _storage_file_path(self, ftp: ftplib.FTP_TLS, file_name: str) -> str:
        """*file_name* as a full path on the printer's storage."""
        name = str(file_name or "").strip()
        storage: str | None = None
        if not name.startswith("/"):
            storage = self._detect_storage_path(ftp)
            name = f"{storage}/{posixpath.basename(name)}"
        safe_path = posixpath.normpath(name)
        if any(safe_path.startswith(d + "/") for d in self._STORAGE_DIRS):
            return safe_path
        # A file directly in the top folder, on a printer whose storage that folder is.
        top_level = posixpath.dirname(safe_path) == "/" and bool(posixpath.basename(safe_path))
        if not top_level or (storage if storage is not None else self._detect_storage_path(ftp)) != _ROOT_STORAGE:
            raise PrinterError(
                f"File path must be inside the printer storage ({', '.join(self._STORAGE_DIRS)}), "
                f"got: {file_name!r}"
            )
        return safe_path

    def will_record(self, plate: str | None, kwargs: dict[str, Any]) -> bool:
        """Whether this printer will record its own video of the sliced file
        *plate* when the print starts."""
        from kiln.printers.print_gate import printed_plate_number

        with self._state_lock:
            status = dict(self._last_status)
        return bambu_own_video.has_room(status) and bambu_own_video.file_records(plate, printed_plate_number(kwargs))

    def read_print_file(self, file_name: str) -> bytes | None:
        """The printer's own copy of *file_name*, read back over FTPS; ``None`` for a job in internal storage."""
        if self._kept_internally(file_name):
            return None
        ftp = self._ftp_connect()
        try:
            path = self._storage_file_path(ftp, file_name)
            chunks: list[bytes] = []
            size = 0
            too_big = False

            def _take(chunk: bytes) -> None:
                nonlocal size, too_big
                if too_big:
                    return
                size += len(chunk)
                if size > self._READ_BACK_CAP_BYTES:
                    too_big = True
                    chunks.clear()
                    return
                chunks.append(chunk)

            try:
                ftp.retrbinary(f"RETR {path}", _take)
            except Exception as exc:
                raise PrinterError(
                    f"Kiln couldn't read {file_name} back from the printer: {_plain_words.said(exc)}. "
                    "Use `printer_files` to check the file is there.",
                    cause=exc,
                ) from exc
            if too_big:
                raise PrinterError(
                    f"{file_name} is larger than the {self._READ_BACK_CAP_BYTES // (1024 * 1024)} MB "
                    "read-back cap, so Kiln could not inspect it; start it from the printer's "
                    "own screen or re-slice through Kiln."
                )
            return b"".join(chunks)
        finally:
            try:
                ftp.quit()
            except Exception as exc:
                logger.debug("Failed to quit FTP session after read-back: %s", exc)

    def print_file_identity(self, file_name: str) -> tuple[int | None, int | None] | None:
        """``(size, time stamp)`` of *file_name* on the printer, over FTPS
        ``SIZE`` and ``MDTM``; either part ``None`` when the printer does
        not answer that one.  ``None`` for a job in internal storage."""
        if self._kept_internally(file_name):
            return None
        ftp = self._ftp_connect()
        try:
            path = self._storage_file_path(ftp, file_name)
            size: int | None = None
            stamp: int | None = None
            with contextlib.suppress(Exception):
                ftp.voidcmd("TYPE I")
            with contextlib.suppress(Exception):
                found = ftp.size(path)
                size = int(found) if found is not None else None
            with contextlib.suppress(Exception):
                reply = ftp.sendcmd(f"MDTM {path}")
                code, _, when = str(reply).partition(" ")
                if code == "213":
                    import datetime

                    stamp = int(
                        datetime.datetime.strptime(when.strip()[:14], "%Y%m%d%H%M%S")
                        .replace(tzinfo=datetime.timezone.utc)
                        .timestamp()
                    )
            return size, stamp
        finally:
            try:
                ftp.quit()
            except Exception as exc:
                logger.debug("Failed to quit FTP session after reading a file's size: %s", exc)

    # ------------------------------------------------------------------
    # PrinterAdapter -- copying the printer's own files (read-only)
    # ------------------------------------------------------------------

    @staticmethod
    def _fetch_path(where: dict[str, Any]) -> str:
        """The file server path *where* names, made plain."""
        return "/" + "/".join(where_parts(where.get("path") if isinstance(where, dict) else None))

    @staticmethod
    def _ftp_done(ftp: ftplib.FTP_TLS) -> None:
        """End an FTPS session, closing it when the printer does not answer the goodbye."""
        try:
            ftp.quit()
        except Exception:  # noqa: BLE001
            with contextlib.suppress(Exception):
                ftp.close()

    @staticmethod
    def _fetch_failed(what: str, exc: Exception) -> PrinterError:
        """The failure for a read of the file server that did not come through."""
        if isinstance(exc, ftplib.error_perm) and str(exc)[:3] == "550":
            return PrinterError(f"Kiln couldn't {what}: the printer has nothing at that place.", cause=exc)
        why = _plain_words.said(exc).strip().rstrip(".")
        return PrinterError(f"Kiln couldn't {what}: {why}.", cause=exc)

    def list_folder(self, where: dict[str, Any]) -> list[FolderEntry] | None:
        """The entries of a folder on the file server, over MLSD, LIST or NLST."""
        folder = self._fetch_path(where)
        ftp = self._ftp_connect()
        try:
            return self._folder_entries(ftp, folder)
        except Exception as exc:
            raise self._fetch_failed("list that folder on the printer", exc) from exc
        finally:
            self._ftp_done(ftp)

    @staticmethod
    def _folder_entries(ftp: ftplib.FTP_TLS, folder: str) -> list[FolderEntry]:
        """What *folder* holds: MLSD first, then LIST, then NLST."""

        def entry(name: str, size: int | None, is_dir: bool) -> FolderEntry:
            return FolderEntry(name, size, is_dir, {"path": posixpath.join(folder, name)})

        try:
            found = []
            for name, facts in ftp.mlsd(folder):
                kind = str(facts.get("type") or "").lower()
                if name in (".", "..") or kind in ("cdir", "pdir"):
                    continue
                size = str(facts.get("size") or "")
                found.append(entry(name, int(size) if size.isdigit() else None, kind == "dir"))
            return found
        except ftplib.error_perm as exc:
            if str(exc)[:3] not in ("500", "502"):
                raise
        lines: list[str] = []
        try:
            ftp.retrlines(f"LIST {folder}", lines.append)
        except ftplib.error_perm:
            names = [posixpath.basename(n.rstrip("/")) for n in ftp.nlst(folder)]
            return [entry(n, None, False) for n in names if n not in ("", ".", "..")]
        found = []
        for line in lines:
            parts = line.split(None, 8)
            if len(parts) < 9 or parts[8] in (".", ".."):
                continue
            found.append(entry(parts[8], int(parts[4]) if parts[4].isdigit() else None, line.startswith("d")))
        return found

    def read_small_file(self, where: dict[str, Any], max_bytes: int) -> bytes | None:
        """The first *max_bytes* of a file on the file server, over RETR."""
        path = self._fetch_path(where)
        taken = bytearray()

        def take(chunk: bytes) -> None:
            taken.extend(chunk[: max(0, max_bytes - len(taken))])
            if len(taken) >= max_bytes:
                raise _EnoughRead

        ftp = self._ftp_connect()
        try:
            ftp.retrbinary(f"RETR {path}", take)
        except _EnoughRead:
            pass
        except Exception as exc:
            raise self._fetch_failed("read that file on the printer", exc) from exc
        finally:
            self._ftp_done(ftp)
        return bytes(taken)

    def fetch_file(self, where: dict[str, Any], out: BinaryIO, max_bytes: int) -> int | None:
        """Write a file on the file server to *out*, over SIZE and RETR."""
        path = self._fetch_path(where)
        written = 0

        def write(chunk: bytes) -> None:
            nonlocal written
            written += len(chunk)
            if written > max_bytes:
                raise over_cap()
            out.write(chunk)

        ftp = self._ftp_connect()
        try:
            known: int | None = None
            with contextlib.suppress(Exception):
                ftp.voidcmd("TYPE I")
                known = ftp.size(path)
            if isinstance(known, int) and known > max_bytes:
                raise over_cap()
            ftp.retrbinary(f"RETR {path}", write)
        except FetchCapReached:
            raise
        except Exception as exc:
            raise self._fetch_failed("copy that file from the printer", exc) from exc
        finally:
            self._ftp_done(ftp)
        return written

    def delete_file(self, file_path: str) -> bool:
        """Delete a file from the printer's storage via FTPS."""
        if self._kept_internally(file_path):
            raise PrinterError(
                f"Kiln can't delete {fence(posixpath.basename(str(file_path)))}: it is in the printer's "
                "internal storage, which Kiln only sends jobs into. Delete it on the printer's screen."
            )
        try:
            ftp = self._ftp_connect()
        except PrinterError:
            raise

        try:
            safe_path = self._storage_file_path(ftp, file_path)
        except PrinterError:
            with contextlib.suppress(Exception):
                ftp.quit()
            raise

        try:
            ftp.delete(safe_path)
            return True
        except Exception as exc:
            raise PrinterError(
                f"Kiln couldn't delete {file_path} from the printer: {_plain_words.said(exc)}. "
                "The file may not be there; check its name with `printer_files`, then try again.",
                cause=exc,
            ) from exc
        finally:
            try:
                ftp.quit()
            except Exception as exc:
                logger.debug("Failed to quit FTP session after delete: %s", exc)

    # ------------------------------------------------------------------
    # Webcam (optional)
    # ------------------------------------------------------------------

    def get_snapshot(self) -> bytes | None:
        """Capture a webcam snapshot over the camera transport this printer uses."""
        transport = self._camera_transport()
        if transport == "rtsps":
            return self._rtsps_still()
        if transport == "port6000":
            frame = self._capture_jpeg_frame(first_picture=STREAM_FIRST_FRAME_WAIT, raise_errors=True)
            if frame:
                return frame
            raise CameraStreamError(_NO_PICTURE, code="CAMERA_UNREACHABLE", detail=_NO_FRAME)
        port_error: CameraStreamError | None = None
        try:
            frame = self._capture_jpeg_frame(raise_errors=True)
            if frame:
                return frame
        except CameraStreamError as exc:
            logger.debug("Port 6000 JPEG capture failed, trying RTSPS fallback", exc_info=True)
            port_error = exc
        if not _find_ffmpeg() and not self._stream_answers():
            # Nothing is fetched for a stream this printer does not have: the port's answer stands.
            said, code, detail = (
                (str(port_error), port_error.code, port_error.detail) if port_error
                else (_NO_PICTURE, "CAMERA_UNREACHABLE", f"{_NO_FRAME}; nothing answered where a stream would be")
            )
            raise self._camera_failure(said, code=code, detail=detail) from port_error
        try:
            return self._capture_rtsps_frame()
        except PrinterError as exc:
            from kiln import camera_addon

            if exc.code in camera_addon.ADDON_CODES:
                raise
            if port_error is None:
                said, detail = str(exc), exc.detail
            else:
                said, detail = str(port_error), f"port 6000: {port_error.detail or port_error}; RTSPS: {exc.detail or exc}"
            code = port_error.code if port_error else "CAMERA_UNREACHABLE"
            raise self._camera_failure(said, code=code, detail=detail) from exc

    def _stream_answers(self) -> bool:
        """Whether something answers where a printer that streams its camera would: no access code, no video."""
        from kiln.printers.base import CAMERA_HANDSHAKE_ADDRESS_TIMEOUT

        try:
            ssock = _connect_camera_tls(
                self._host, _RTSPS_PORT, self._camera_tls_context(), timeout=CAMERA_HANDSHAKE_ADDRESS_TIMEOUT
            )
        except CameraStreamError:
            return False
        with contextlib.suppress(OSError):
            ssock.close()
        return True

    def _camera_family(self) -> str:
        """The model the camera transport falls back to: declared, else what the printer says it is.

        A declaration names a model only when it is a catalog id; one Kiln
        cannot place gives way to the printer's own serial and report.
        """
        declared = self._family() if self._printer_model.startswith("bambu_") else ""
        if declared:
            return declared
        serial_family, mqtt_family, _ = self._identity_families()
        if serial_family and mqtt_family and serial_family != mqtt_family:
            return ""
        return serial_family or mqtt_family or ""

    def _camera_report(self) -> str:
        """What the printer's last status report said about its camera, or ``""``."""
        with self._state_lock:
            ipcam = self._last_status.get("ipcam")
            ipcam = dict(ipcam) if isinstance(ipcam, dict) else None
        return _announced_camera_transport(ipcam)

    def _camera_transport(self) -> str:
        """``"rtsps"``, ``"port6000"`` or ``""``: the printer's own report first, then its model."""
        announced = self._camera_report()
        if announced in ("rtsps", "port6000"):
            return announced
        family = self._camera_family()
        if family in _RTSPS_FAMILIES:
            return "rtsps"
        return "port6000" if family in _PORT6000_FAMILIES else ""

    def camera_needs_addon(self) -> bool:
        """Whether this printer's pictures are cut from its camera stream, which needs Kiln's camera add-on."""
        if self._external_camera is not None:
            return super().camera_needs_addon()
        return self._camera_transport() == "rtsps"

    def _liveview_reported_off(self) -> bool:
        """Whether the last report said liveview is off: possibly stale, so it explains a failure, never prevents a try."""
        # The switch does not gate the port-6000 feed, so it explains nothing there.
        return self._camera_report() == "off" and self._camera_family() not in _PORT6000_FAMILIES

    def _camera_failure(self, said: str, *, code: str, detail: str) -> CameraStreamError:
        """A failed camera read in words, said as the printer's liveview report when it has one."""
        if self._liveview_reported_off():
            return CameraStreamError(_LIVEVIEW_OFF, code="CAMERA_LIVEVIEW_OFF", detail=detail)
        return CameraStreamError(said, code=code, detail=detail)

    def _rtsps_still(self) -> bytes:
        """One frame from a printer whose camera is RTSPS."""
        program = _stream_program()
        try:
            return self._capture_rtsps_frame(program)
        except PrinterError as exc:
            if exc.code == CAMERA_PROGRAM_REFUSED:
                raise
            raise self._camera_failure(_plain_words.sentence(exc), code="CAMERA_UNREACHABLE", detail=exc.detail) from exc

    def _camera_auth_packet(self) -> bytes:
        """The 80-byte camera auth packet for this printer's access code."""
        return _camera_auth_packet(self._access_code)

    def _camera_tls_context(self) -> ssl.SSLContext:
        """The TLS context the camera port is opened with."""
        ctx = self._build_tls_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def _camera_then(self) -> str:
        """What to do when this printer's camera lets Kiln down."""
        return _TRY_AGAIN_HINT if self._camera_transport() == "port6000" else _LIVEVIEW_HINT

    def camera_frame_source(
        self, *, port: int | None = None, timeout: float | None = None, first_picture: float | None = None
    ) -> BambuPort6000Source:
        """The relay's continuous port-6000 source for this printer."""
        return BambuPort6000Source(
            self._host,
            self._camera_auth_packet(),
            self._camera_tls_context(),
            port=_CAMERA_PORT if port is None else port,
            timeout=float(self._timeout if timeout is None else timeout),
            first_picture=first_picture,
            then=self._camera_then(),
        )

    def _capture_jpeg_frame(
        self, *, timeout: float = 5.0, first_picture: float | None = None, raise_errors: bool = False
    ) -> bytes | None:
        """Capture ONE JPEG frame via the TLS+JPEG protocol on port 6000."""
        source = self.camera_frame_source(timeout=timeout, first_picture=first_picture)
        stop = threading.Event()
        try:
            for frame in source.frames(stop):
                stop.set()
                return frame
        except CameraStreamError as exc:
            if raise_errors:
                raise
            logger.debug("Port 6000 JPEG capture failed: %s", exc)
        return None

    def _family(self) -> str:
        """The config-declared family (``"a1"`` for ``bambu_a1``), or ``""``."""
        model = self._printer_model
        return model[len("bambu_") :] if model.startswith("bambu_") else model

    def _own_camera_handshake(self) -> CameraHandshake:
        """Open the camera port, complete TLS, hang up: no access code, no video."""
        from kiln.printers.base import CAMERA_HANDSHAKE_ADDRESS_TIMEOUT

        if self._camera_transport() == "rtsps":
            port, where, proven = (
                _RTSPS_PORT,
                "bambu_rtsps_322",
                "The RTSPS camera port completed a TLS handshake. Kiln has no RTSP client "
                "that asks without opening the stream, so nothing past the handshake was "
                "checked.",
            )
        else:
            port, where, proven = (
                _CAMERA_PORT,
                "bambu_port6000",
                "The camera port completed a TLS handshake. Kiln sent no access code and "
                "read no video, so whether the code is accepted is learned when video "
                "first starts.",
            )
        try:
            ssock = _connect_camera_tls(
                self._host, port, self._camera_tls_context(), timeout=CAMERA_HANDSHAKE_ADDRESS_TIMEOUT,
                then=self._camera_then(),
            )
        except CameraStreamError as exc:
            detail = _LIVEVIEW_OFF if self._liveview_reported_off() else str(exc)
            return CameraHandshake(False, where, detail)
        with contextlib.suppress(OSError):
            ssock.close()
        return CameraHandshake(True, where, proven)

    def stream_capability(self) -> StreamCapability:
        """Whether Kiln's local relay can carry this printer's live video."""
        if self._external_camera is not None:
            return super().stream_capability()
        if self._camera_transport() == "rtsps":
            from kiln import camera_addon

            reason = camera_addon.no_live_video(here=bool(_find_ffmpeg()))
            return StreamCapability(False, "rtsp", reason, requires=(camera_addon.RESULT_KEY,))
        return StreamCapability(
            True,
            "bambu_port6000",
            # The screen's camera toggle is not a requirement for this feed
            requires=("LAN Only mode with the printer's LAN access code",),
        )

    def frame_source(self) -> Any | None:
        if self._external_camera is not None:
            return super().frame_source()
        if not self.stream_capability().available:
            return None
        return self.camera_frame_source()

    def _capture_rtsps_frame(self, program: str | None = None) -> bytes:
        """One frame cut from this printer's camera stream; *program* is looked up when not given."""
        return capture_rtsp_frame(
            self._raw_stream_url(),
            ffmpeg=program or _stream_program(),
            who="the printer's camera",
            then=_LIVEVIEW_HINT,
            signs_its_own=True,
        )

    def _raw_stream_url(self) -> str:
        """Return the real RTSPS URL with embedded credentials (internal use only)."""
        return f"rtsps://bblp:{self._access_code}@{self._host}:{_RTSPS_PORT}/streaming/live/1"

    def get_stream_url(self) -> str | None:
        """Return the RTSPS stream URL for X1 series printers."""
        return f"rtsps://bblp:****@{self._host}:{_RTSPS_PORT}/streaming/live/1"

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    def disconnect(self) -> None:
        """Disconnect the MQTT client and release the printer's LAN slot."""
        self._stop_idle_reaper()
        with self._connect_lock:
            if self._mqtt_client is not None:
                client = self._mqtt_client
                self._mqtt_client = None
                self._safe_stop_client(client)
                self._mqtt_connected.clear()
                with self._state_lock:
                    self._connected = False
            self._pending_outcomes_reconciled = False

    def update_credentials(self, access_code: str) -> None:
        """Update the access code and force MQTT reconnection."""
        self._access_code = access_code
        self.disconnect()
        self.forget_last_failure()
        logger.info("Access code updated; MQTT will reconnect on next operation")

    # ------------------------------------------------------------------
    # Dunder helpers
    # ------------------------------------------------------------------

    def __repr__(self) -> str:
        return f"<BambuAdapter host={self._host!r} serial={self._serial!r}>"

    def __del__(self) -> None:
        if hasattr(self, "_mqtt_client") and self._mqtt_client is not None:
            with contextlib.suppress(Exception):
                self._mqtt_client.disconnect()
            self._mqtt_client = None
