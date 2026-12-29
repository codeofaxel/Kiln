"""Printer discovery -- find 3D printers on the local network.

Several searches run side by side and their results are merged:

1. printers that advertise themselves by name (mDNS/Bonjour, when the
   zeroconf library is installed);
2. Bambu Lab printers announcing themselves on the network;
3. every address on the subnet, asked for the printer software Kiln knows;
4. every address on the subnet, checked for the ports a printer with no web
   page answers on.

A search that could not run, or ran out of time, says so: each one leaves a
line in the ``report`` a caller hands in, and :func:`nothing_found` turns a
scan that found nothing into what each search did and what to do next.
"""

from __future__ import annotations

import concurrent.futures
import errno
import logging
import platform
import re
import socket
import struct
import time
from dataclasses import asdict, dataclass, field
from typing import Any

import requests  # already a kiln dependency

logger = logging.getLogger(__name__)


def _is_wsl() -> bool:
    """Return True if running inside WSL 2 (or 1)."""
    try:
        release = platform.release().lower()
        return "microsoft" in release or "wsl" in release
    except Exception as exc:
        logger.debug("WSL detection failed: %s", exc)
        return False


@dataclass
class DiscoveredPrinter:
    """A printer found on the network."""

    host: str
    port: int
    printer_type: str  # "octoprint", "moonraker", "creality", "bambu", "elegoo", "prusalink", "duet", "unknown"
    name: str = ""
    version: str = ""
    serial: str = ""
    api_available: bool = False
    discovered_at: float = field(default_factory=time.time)
    discovery_method: str = ""  # "mdns", "ssdp", "http_probe", "lan_port", "manual"
    trusted: bool = False

    @property
    def address(self) -> str:
        """The host a saved config wants for this printer.

        HTTP backends keep the port they answered on (OctoPrint on 80 or
        5000, Moonraker and Creality on 7125, 4408 or 80, PrusaLink on 80 or
        8080), or the saved printer is looked for on port 80.  Bambu and Elegoo speak
        MQTT / SDCP on fixed ports their adapters own, so they get the bare
        address.
        """
        if self.printer_type in ("bambu", "elegoo"):
            return self.host
        return self.host if self.port in (0, 80) else f"{self.host}:{self.port}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# Well-known ports and paths for each printer type
_PROBE_TARGETS = [
    # (port, path, expected_key, printer_type)
    (80, "/api/version", "text", "octoprint"),
    (5000, "/api/version", "text", "octoprint"),  # common OctoPrint port
    (7125, "/server/info", "klippy_state", "moonraker"),
    (80, "/server/info", "klippy_state", "moonraker"),
    (4408, "/server/info", "klippy_state", "moonraker"),  # Elegoo Neptune 4 / OrangeStorm Giga Fluidd port
    # RepRapFirmware serves its web interface on port 80; rr_connect's
    # boardType identifies a Duet.  A board with a machine password set
    # (M551) is not discovered; register those manually.
    (80, "/rr_connect", "boardType", "duet"),
    (80, "/api/v1/status", "printer", "prusalink"),  # PrusaLink on default port
    (8080, "/api/v1/status", "printer", "prusalink"),  # PrusaLink alternate port
    (8883, None, None, "bambu"),  # Bambu MQTT port (no HTTP probe)
    (3030, None, None, "elegoo"),  # Elegoo SDCP WebSocket port (no HTTP probe)
]

#: The ports a printer with no web page answers on, and the kind of printer
#: that uses each.  Another device can answer on the same port, so a printer
#: found this way is unconfirmed until its own details are given.
_LAN_PORTS: tuple[tuple[int, str], ...] = tuple(
    (port, printer_type) for port, path, _key, printer_type in _PROBE_TARGETS if path is None
)

#: Said with a printer found only by the port it answers on.
UNCONFIRMED = (
    "Something at this address answers the way a {maker} printer does. Kiln has not confirmed "
    "it is a printer: check the address against the one on the printer's own screen."
)
_MAKERS = {"bambu": "Bambu Lab", "elegoo": "Elegoo"}


def unconfirmed_note(found: DiscoveredPrinter) -> str | None:
    """What to say about a printer found only by the port it answers on;
    ``None`` for one that identified itself."""
    if found.discovery_method != "lan_port":
        return None
    return UNCONFIRMED.format(maker=_MAKERS.get(found.printer_type, "networked"))


# mDNS service types to browse
_MDNS_SERVICES = [
    ("_octoprint._tcp.local.", "octoprint"),
    ("_moonraker._tcp.local.", "moonraker"),
    ("_snapmaker._tcp.local.", "moonraker"),
    ("_http._tcp.local.", "unknown"),
]
#: Services that announce another port than the printer's web interface, and the interface's port.
_MDNS_API_PORT: dict[str, int] = {"_snapmaker._tcp.local.": 7125}


def discover_printers(
    timeout: float = 12.0,
    subnet: str | None = None,
    methods: list[str] | None = None,
    report: list[dict[str, Any]] | None = None,
) -> list[DiscoveredPrinter]:
    """Run discovery using all available methods.

    Args:
        timeout: Seconds each search gets.  The pass over every address
            gets at least :data:`_PASS_FLOOR_S`, and ends sooner when it has
            checked them all.
        subnet: Optional subnet to scan (e.g. "192.168.1"). If None,
            auto-detects from the default network interface.
        methods: List of methods to use.  Default: every one of
            :data:`DEFAULT_METHODS`.
        report: A list this fills with one entry per search: ``method``,
            ``ran`` (whether it could look at all), ``found`` and ``said``
            (one sentence on what it did).

    Returns:
        List of discovered printers, deduplicated by host+port.  A Klipper
        printer that asks for its key is left out and named in *report*, with
        what it needs.
    """
    if methods is None:
        methods = list(DEFAULT_METHODS)
    told: list[dict[str, Any]] = report if report is not None else []

    if _is_wsl():
        if subnet is None:
            logger.warning(
                "Running on WSL 2. Auto-detected subnet will be the WSL "
                "virtual network, not your home network. For best results, "
                "provide the home network subnet explicitly, e.g. "
                "discover_printers(subnet='192.168.1')"
            )
        if "mdns" in methods:
            logger.info(
                "mDNS discovery is unreliable on WSL 2 due to NAT. "
                "Consider using explicit printer IPs or providing a subnet."
            )

    all_printers: list[DiscoveredPrinter] = []

    def _run_method(method: str) -> list[DiscoveredPrinter]:
        if method == "mdns":
            return _try_mdns(timeout=timeout, report=told)
        if method == "ssdp":
            return _try_ssdp(timeout=timeout, report=told)
        if method in ("http_probe", "lan_port"):
            scan_subnet = subnet or _detect_subnet()
            if scan_subnet is None:
                logger.warning("Could not detect the subnet; no addresses were checked")
                _tell(told, method, ran=False, said=_NO_SUBNET)
                return []
            if method == "lan_port":
                return _try_lan_ports(scan_subnet, timeout=timeout, report=told)
            return _try_http_probe(scan_subnet, timeout=timeout, report=told)
        logger.warning("Unknown discovery method: %s", method)
        return []

    # Run the strategies concurrently — each gets the full timeout window,
    # and the results are merged.
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(methods))) as executor:
        future_to_method = {executor.submit(_run_method, m): m for m in methods}
        done, _ = concurrent.futures.wait(future_to_method, timeout=_pass_seconds(timeout) + 5)
        for future in done:
            try:
                all_printers.extend(future.result())
            except Exception:
                logger.exception("Discovery method '%s' failed", future_to_method[future])
                _tell(told, future_to_method[future], ran=False, said=_SEARCH_FAILED)

    deduped = _deduplicate(all_printers)
    _type_creality(deduped, timeout=_ANSWER_TIMEOUT_S)
    listed = [p for p in deduped if not _asks_for_its_key(p)]
    for printer in deduped:
        if _asks_for_its_key(printer):
            _tell(told, "http_probe", ran=False, found=1, said=_key_wanted(printer))
    _annotate_trust(listed)
    return listed


#: How long an address has to open its first connection, and how long each
#: port after that.
_FIRST_CONNECT_S = 1.2
_NEXT_CONNECT_S = 0.5
#: How many times a port is tried before its other questions are skipped.
_TRIES_TO_OPEN = 2
#: How long an address that accepted a connection has to answer, and how long
#: once it has left a question unanswered.
_ANSWER_TIMEOUT_S = 2.0
_ANSWER_AGAIN_S = 0.5
#: How many addresses each of the two passes over the network asks at once.
#: Each holds a connection, and a program a desktop app starts may have 256 files open.
_ASKED_AT_ONCE = 85
#: The least time the pass over every address gets, in seconds.
_PASS_FLOOR_S = 16.0


def _pass_seconds(timeout: float) -> float:
    """How long the pass over every address may take."""
    return max(timeout, _PASS_FLOOR_S)


#: Every search, in the order a report lists them.
DEFAULT_METHODS: tuple[str, ...] = ("mdns", "ssdp", "http_probe", "lan_port")

_NO_SUBNET = "Could not tell which network this computer is on, so no addresses were checked."
_SEARCH_FAILED = "One of the searches stopped before it finished."
#: What a person can always do, whatever a scan found.
ADD_BY_ADDRESS = (
    "A printer can still be added by its address: read the address off the printer's own screen, "
    "then set it up with `register_printer`, which says what else that kind of printer needs."
)


def _tell(report: list[dict[str, Any]] | None, method: str, *, ran: bool, said: str, found: int = 0) -> None:
    if report is not None:
        report.append({"method": method, "ran": ran, "found": found, "said": said})


def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _how_many(n: int, verb: str) -> str:
    """``none answered``, ``one answered``, ``3 answered``."""
    return f"{'none' if n == 0 else 'one' if n == 1 else n} {verb}"


def nothing_found(report: list[dict[str, Any]]) -> dict[str, Any]:
    """What a scan that found no printers says: ``message`` (one sentence),
    ``searched`` (what each search did, in the order it is listed) and
    ``next`` (what the person can do now)."""
    order = {method: i for i, method in enumerate(DEFAULT_METHODS)}
    rows = sorted(report, key=lambda row: order.get(str(row.get("method")), len(order)))
    could_not = [row for row in rows if not row.get("ran")]
    if any(row.get("found") for row in could_not):
        message = "Kiln found a printer on this network that asks for its key before it answers."
    elif rows and len(could_not) == len(rows):
        message = "Kiln could not search this network for printers."
    elif could_not:
        message = "Kiln found no printers on this network, and part of the search could not run."
    else:
        message = "Kiln found no printers on this network."
    return {"message": message, "searched": [str(row["said"]) for row in rows if row.get("said")], "next": ADD_BY_ADDRESS}


def _identified(
    host: str,
    port: int,
    printer_type: str,
    expected_key: str | None,
    resp: requests.Response,
    method: str,
    found: list[DiscoveredPrinter],
) -> DiscoveredPrinter | None:
    """The printer *resp* says is at this address, or ``None``.  *found* is
    what the same address answered as before."""
    name = version = ""
    let_in = True
    if resp.status_code == 200:
        data = resp.json()
        if printer_type == "moonraker" and isinstance(data, dict) and isinstance(data.get("result"), dict):
            data = data["result"]
        if not isinstance(data, dict) or expected_key not in data:
            return None
        name = data.get("text", data.get("hostname", ""))
        if printer_type == "octoprint":
            if "moonraker" in str(name).lower():
                return None  # a Klipper printer, listed as itself
            version = data.get("server", "")
        elif printer_type == "moonraker":
            name = name or _klipper_hostname(host, port)
            version = data.get("klippy_state", "")
        elif printer_type == "prusalink":
            name = data.get("printer", {}).get("state", "PrusaLink")
        elif printer_type == "duet":
            # rr_connect reports the controller model, which is the
            # only human-readable identity the board offers here.
            name = data.get("boardType", "Duet")
    elif resp.status_code == 401 and printer_type == "moonraker" and _is_klippers_refusal(resp):
        let_in = False
    elif resp.status_code == 401 and printer_type == "prusalink":
        # Prusa Link requires auth: a 401 still means it is there, unless it is a Klipper printer's.
        klipper_here = any(p.printer_type == "moonraker" for p in found)
        if _is_klippers_refusal(resp) or (klipper_here and not _asks_as_prusa_link_does(resp)):
            return None
        name = "PrusaLink"
    else:
        return None
    return DiscoveredPrinter(
        host=host,
        port=port,
        printer_type=printer_type,
        name=str(name),
        version=str(version),
        api_available=let_in,
        discovery_method=method,
    )


def _is_klippers_refusal(resp: requests.Response) -> bool:
    """Whether *resp* is a Klipper printer turning down a question asked without its key."""
    try:
        return resp.json()["error"]["code"] == resp.status_code
    except (ValueError, KeyError, TypeError, RecursionError):
        return False


def _asks_as_prusa_link_does(resp: requests.Response) -> bool:
    """Whether *resp* asks for the kind of login Prusa Link takes."""
    return resp.headers.get("WWW-Authenticate", "").lower().startswith(("digest", "apikey"))


def _asks_for_its_key(found: DiscoveredPrinter) -> bool:
    """Whether *found* is a Klipper printer that answers only with its key."""
    return found.printer_type in ("moonraker", "creality") and not found.api_available


def _key_wanted(found: DiscoveredPrinter) -> str:
    """What to say about a Klipper printer that answers only with its key."""
    from kiln.printer_backends import backend_for, needs_sentence

    backend = backend_for(found.printer_type)
    needs = needs_sentence(found.printer_type, backend.needs if backend else ())
    return f"The printer at {found.address} answered and asked for its key. {needs}"


def _klipper_hostname(host: str, port: int) -> str:
    """The name a Klipper printer gives itself, or ``""``."""
    try:
        result = requests.get(f"http://{host}:{port}/printer/info", timeout=_ANSWER_TIMEOUT_S).json().get("result")
        return str(result.get("hostname") or "") if isinstance(result, dict) else ""
    except (requests.RequestException, ValueError, AttributeError, OSError):
        return ""


def _already_found(printer_type: str, found: list[DiscoveredPrinter]) -> bool:
    """Whether this is the same Klipper printer answering on a second port."""
    return printer_type == "moonraker" and any(p.printer_type == "moonraker" and p.api_available for p in found)


def _keep(printer: DiscoveredPrinter | None, found: list[DiscoveredPrinter]) -> None:
    """Add *printer* to what its address answered as.  A Klipper printer is
    listed once, at a port that answers without its key when there is one."""
    if printer is None:
        return
    if printer.printer_type == "moonraker":
        asked_for_key = [p for p in found if p.printer_type == "moonraker"]
        if asked_for_key and not printer.api_available:
            return
        for p in asked_for_key:
            found.remove(p)
    found.append(printer)


#: The page a Creality printer names its own model on.
_CREALITY_PAGE_PORT = 80
_CREALITY_PAGE = "/info"


def _creality_makes(model: str) -> bool:
    """Whether *model*, as a printer names itself, is one Creality makes: its
    code (``F008``), or a name Kiln's catalog has a Creality printer under."""
    from kiln.printer_declaration import PrinterDeclarationError, declare_printer

    named = model.split("_", 1)[0]  # "K1C_CFS-C" is a K1C
    if re.fullmatch(r"F\d{3}", named):
        return True
    for spelled in (named, named.removeprefix("CR-")):  # "CR-K1 Max" is a K1 Max
        try:
            if declare_printer(None, spelled).make == "Creality":
                return True
        except PrinterDeclarationError:
            continue
    return False


def _says_it_is_a_creality(host: str, timeout: float) -> bool:
    """Whether the printer at *host* names itself as a model Creality makes."""
    try:
        page = requests.get(f"http://{host}:{_CREALITY_PAGE_PORT}{_CREALITY_PAGE}", timeout=timeout).json()
        return bool(page["mac"]) and _creality_makes(page["model"])
    except Exception:  # noqa: BLE001 -- a page Kiln cannot read names no printer
        return False


def _type_creality(printers: list[DiscoveredPrinter], *, timeout: float) -> None:
    """Type each Klipper printer that says it is a Creality as one, so it is
    set up with its filament box and its camera."""
    klipper = [p for p in printers if p.printer_type == "moonraker"]
    if not klipper:
        return
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=min(len(klipper), _ASKED_AT_ONCE))
    try:
        asked = {executor.submit(_says_it_is_a_creality, p.host, timeout): p for p in klipper}
        done, _late = concurrent.futures.wait(asked, timeout=timeout * 2)
        for future in done:
            if future.result():
                asked[future].printer_type = "creality"
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


def probe_host(host: str, timeout: float = 3.0) -> list[DiscoveredPrinter]:
    """Probe a specific host for known printer services.

    Tries each known port/path combination and returns all matches.
    This is useful for verifying a manually-provided host.
    """
    results: list[DiscoveredPrinter] = []

    for port, path, expected_key, printer_type in _PROBE_TARGETS:
        # Skip Bambu MQTT-only entries (no HTTP probe possible)
        if path is None:
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.settimeout(timeout)
                result = sock.connect_ex((host, port))
                sock.close()
                if result == 0:
                    results.append(
                        DiscoveredPrinter(
                            host=host,
                            port=port,
                            printer_type=printer_type,
                            api_available=False,
                            discovery_method="manual",
                        )
                    )
            except OSError:
                pass
            continue

        if _already_found(printer_type, results):
            continue
        url = f"http://{host}:{port}{path}"
        try:
            resp = requests.get(url, timeout=timeout)
            _keep(_identified(host, port, printer_type, expected_key, resp, "manual", results), results)
        except (requests.ConnectionError, requests.Timeout, requests.JSONDecodeError, OSError):
            pass

    _type_creality(results, timeout=timeout)
    return results


def _try_mdns(timeout: float, report: list[dict[str, Any]] | None = None) -> list[DiscoveredPrinter]:
    """Discover printers via mDNS/Bonjour (requires zeroconf)."""
    try:
        from zeroconf import ServiceBrowser, Zeroconf  # type: ignore[import-untyped]
    except ImportError:
        logger.debug("zeroconf library not installed; skipping mDNS discovery. Install it with: pip install zeroconf")
        _tell(
            report, "mdns", ran=False,
            said="Did not look for printers that advertise themselves by name: "
            "that search needs an add-on this computer does not have.",
        )
        return []

    results: list[DiscoveredPrinter] = []

    class _Listener:
        """Collect discovered services."""

        def __init__(self, printer_type: str) -> None:
            self.printer_type = printer_type

        def add_service(self, zc: Zeroconf, type_: str, name: str) -> None:
            info = zc.get_service_info(type_, name)
            if info is None:
                return
            addresses = info.parsed_addresses()
            if not addresses:
                return
            host = addresses[0]
            port = _MDNS_API_PORT.get(type_, info.port or 80)
            server_name = info.server or name
            results.append(
                DiscoveredPrinter(
                    host=host,
                    port=port,
                    printer_type=self.printer_type,
                    name=server_name,
                    api_available=True,
                    discovery_method="mdns",
                )
            )

        def remove_service(self, zc: Zeroconf, type_: str, name: str) -> None:
            pass

        def update_service(self, zc: Zeroconf, type_: str, name: str) -> None:
            pass

    zc = Zeroconf()
    browsers = []
    try:
        for service_type, printer_type in _MDNS_SERVICES:
            listener = _Listener(printer_type)
            browser = ServiceBrowser(zc, service_type, listener)
            browsers.append(browser)

        # Wait for responses up to the timeout
        time.sleep(min(timeout, 5.0))
    finally:
        zc.close()

    _tell(
        report, "mdns", ran=True, found=len(results),
        said=f"Looked for printers that advertise themselves by name: {_how_many(len(results), 'answered')}.",
    )
    return results


def _parse_ssdp_headers(text: str) -> dict[str, str]:
    """Parse an SSDP / HTTP-style message into a lowercased header dict."""
    headers: dict[str, str] = {}
    for line in text.splitlines()[1:]:  # skip the "NOTIFY * HTTP/1.1" request line
        key, sep, value = line.partition(":")
        if sep:
            headers[key.strip().lower()] = value.strip()
    return headers


#: The port Bambu Lab printers announce themselves on.
_BAMBU_ANNOUNCE_PORT = 2021
_PORT_TAKEN = (
    "Could not listen for Bambu Lab printers announcing themselves: another program on this computer "
    "has that port to itself. Bambu Studio does while it is open; quit it and scan again."
)
_PORT_REFUSED = (
    "Could not listen for Bambu Lab printers announcing themselves: this computer would not open "
    "the port they announce on."
)


def _try_ssdp(timeout: float, report: list[dict[str, Any]] | None = None) -> list[DiscoveredPrinter]:
    """Discover Bambu Lab printers via their SSDP broadcast (UDP 2021).

    Kiln listens on port 2021 (and joins the multicast group there) for the
    printer's ``NOTIFY``, which carries the device IP (``Location``), serial
    (``USN``), model and name.  Two Kiln programs on one computer can listen
    at once; a port another program holds for itself is said in *report*.
    """
    mcast_group = "239.255.255.250"
    ssdp_port = _BAMBU_ANNOUNCE_PORT
    results: list[DiscoveredPrinter] = []
    seen_hosts: set[str] = set()
    listened_s = 0.0
    could_listen = False

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        # Wildcard bind is required: multicast/broadcast NOTIFY frames
        # are not delivered to a socket bound to a single interface
        # address.  Receive-only, and closed as soon as the short
        # discovery window ends.
        sock.bind(("", ssdp_port))
        try:
            mreq = struct.pack("4sl", socket.inet_aton(mcast_group), socket.INADDR_ANY)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        except OSError:
            logger.debug("SSDP multicast join failed; listening for broadcasts only")

        # Listens passively for the printer's periodic NOTIFY; the window
        # spans at least one broadcast interval.
        could_listen = True
        listened_s = min(timeout, 12.0)
        deadline = time.monotonic() + listened_s
        while time.monotonic() < deadline:
            sock.settimeout(max(0.2, deadline - time.monotonic()))
            try:
                data, addr = sock.recvfrom(2048)
            except (TimeoutError, OSError):
                break
            text = data.decode("utf-8", "replace")
            if "bambulab" not in text.lower():
                continue
            headers = _parse_ssdp_headers(text)
            host = headers.get("location") or addr[0]
            if host in seen_hosts:
                continue
            seen_hosts.add(host)
            results.append(
                DiscoveredPrinter(
                    host=host,
                    port=8883,
                    printer_type="bambu",
                    name=headers.get("devname.bambu.com", ""),
                    version=headers.get("devversion.bambu.com", ""),
                    serial=headers.get("usn", ""),
                    api_available=True,
                    discovery_method="ssdp",
                )
            )
    except OSError as exc:
        logger.debug("SSDP discovery failed", exc_info=True)
        if not could_listen:
            _tell(report, "ssdp", ran=False, said=_PORT_TAKEN if exc.errno == errno.EADDRINUSE else _PORT_REFUSED)
            return results
    finally:
        sock.close()

    seconds = _count(max(1, round(listened_s)), "second", "seconds")
    _tell(
        report, "ssdp", ran=True, found=len(results),
        said=f"Listened {seconds} for Bambu Lab printers announcing themselves: {_how_many(len(results), 'heard')}.",
    )
    return results


def _port_answers(host: str, port: int, timeout: float) -> bool:
    """Whether *host* accepts a connection on *port* within *timeout*."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _checked(subnet: str, finished: int, found: int, what: str) -> str:
    """One sentence on a pass over the subnet's addresses."""
    answered = _how_many(found, "answered")
    if finished >= 254:
        return f"Checked every address on {subnet}.x for {what}: {answered}."
    return f"Checked {finished} of the 254 addresses on {subnet}.x for {what} before time ran out: {answered}."


def _try_lan_ports(
    subnet: str, timeout: float, report: list[dict[str, Any]] | None = None
) -> list[DiscoveredPrinter]:
    """Find printers on *subnet* by the port they answer on.

    A printer with no web page to ask (a Bambu Lab or Elegoo printer on a
    local network) still accepts a connection on its own port.  Whatever
    answers there is returned unconfirmed, with no name or serial: the
    person's own details settle which printer it is.
    """
    results: list[DiscoveredPrinter] = []
    per_port = min(max(timeout / 10, 0.3), 1.0)

    def _check(host_num: int) -> list[DiscoveredPrinter]:
        host = f"{subnet}.{host_num}"
        return [
            DiscoveredPrinter(host=host, port=port, printer_type=kind, api_available=False, discovery_method="lan_port")
            for port, kind in _LAN_PORTS
            if _port_answers(host, port, per_port)
        ]

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=_ASKED_AT_ONCE)
    try:
        futures = [executor.submit(_check, i) for i in range(1, 255)]
        done, _pending = concurrent.futures.wait(futures, timeout=timeout)
        for future in done:
            try:
                results.extend(future.result(timeout=0))
            except Exception as exc:  # noqa: BLE001 -- one address never fails the pass
                logger.debug("Port check failed: %s", exc)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    _tell(
        report, "lan_port", ran=True, found=len(results),
        said=_checked(subnet, len(done), len(results), "Bambu Lab and Elegoo printers"),
    )
    return results


def _try_http_probe(
    subnet: str, timeout: float, report: list[dict[str, Any]] | None = None
) -> list[DiscoveredPrinter]:
    """Probe common printer ports on the local subnet.

    Scans hosts 1-254 in the given subnet using a thread pool for
    concurrent probing.  The pass gets :func:`_pass_seconds` and ends there.
    """
    results: list[DiscoveredPrinter] = []
    window = _pass_seconds(timeout)
    # A longer scan waits longer at each address; silent addresses alone never fill the window.
    first_connect = min(max(_FIRST_CONNECT_S, timeout / 10), _ANSWER_TIMEOUT_S)
    next_connect = min(max(_NEXT_CONNECT_S, timeout / 30), _ANSWER_TIMEOUT_S)

    def _probe_single(host_num: int) -> list[DiscoveredPrinter]:
        host = f"{subnet}.{host_num}"
        found: list[DiscoveredPrinter] = []
        unopened = dict.fromkeys((target[0] for target in _PROBE_TARGETS), 0)  # tries that did not open a port
        answer: dict[int, float] = {}  # how long each open port has for its next question
        connect = first_connect

        for port, path, expected_key, printer_type in _PROBE_TARGETS:
            if path is None or unopened[port] >= _TRIES_TO_OPEN or _already_found(printer_type, found):
                continue

            url = f"http://{host}:{port}{path}"
            limits = (first_connect if port in answer else connect, answer.get(port, _ANSWER_TIMEOUT_S))
            connect = next_connect
            try:
                resp = requests.get(url, timeout=limits)
                answer[port] = _ANSWER_TIMEOUT_S
                _keep(_identified(host, port, printer_type, expected_key, resp, "http_probe", found), found)
            except requests.ConnectTimeout:
                unopened[port] += 1
            except requests.Timeout:
                answer[port] = _ANSWER_AGAIN_S
            except (
                requests.ConnectionError,
                requests.JSONDecodeError,
                OSError,
            ):
                pass

        return found

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=_ASKED_AT_ONCE)
    try:
        futures = [executor.submit(_probe_single, i) for i in range(1, 255)]
        done, _pending = concurrent.futures.wait(futures, timeout=window)
        for future in done:
            try:
                results.extend(future.result(timeout=0))
            except Exception as exc:  # noqa: BLE001 -- one address never fails the pass
                logger.debug("Failed to get result from discovery probe future: %s", exc)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    _tell(
        report, "http_probe", ran=True, found=len(results),
        said=_checked(subnet, len(done), len(results), "OctoPrint, Klipper, Prusa Link and Duet printers"),
    )
    return results


def _detect_subnet() -> str | None:
    """Auto-detect the local subnet from the default interface.

    Returns the first three octets of the host's IP (e.g. "192.168.1"),
    or None if detection fails.

    On WSL 2, the default interface returns the virtual network
    (172.x.x.x). This function attempts to detect the Windows host
    gateway and use its subnet instead, since printers are typically
    on the same network as the Windows host.
    """
    try:
        hostname = socket.gethostname()
        ip = socket.gethostbyname(hostname)

        # gethostbyname may return 127.x.x.x on some systems; try a
        # UDP connect trick to find the real LAN address.
        if ip.startswith("127."):
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                # Does not actually send data; just determines the
                # outbound interface.
                s.connect(("10.255.255.255", 1))
                ip = s.getsockname()[0]

        # On WSL 2, the detected IP is on the virtual NAT network
        # (typically 172.x.x.x). Try to find the Windows host gateway
        # which is usually on the home network.
        if _is_wsl() and ip.startswith("172."):
            wsl_subnet = _detect_wsl_host_subnet()
            if wsl_subnet:
                logger.info(
                    "WSL 2 detected. Using Windows host subnet %s instead of virtual network %s",
                    wsl_subnet,
                    ip,
                )
                return wsl_subnet

        parts = ip.split(".")
        if len(parts) == 4:
            return ".".join(parts[:3])
    except OSError:
        logger.debug("Failed to detect local subnet", exc_info=True)

    return None


def _detect_wsl_host_subnet() -> str | None:
    """Try to detect the Windows host's home network subnet from WSL 2.

    Reads /etc/resolv.conf which WSL 2 populates with the Windows host
    IP as the nameserver. This IP is on the host's network and can be
    used to derive the subnet for printer discovery.
    """
    try:
        with open("/etc/resolv.conf", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if line.startswith("nameserver"):
                    parts = line.split()
                    if len(parts) >= 2:
                        ns_ip = parts[1]
                        octets = ns_ip.split(".")
                        if len(octets) == 4 and not ns_ip.startswith("172."):
                            # The nameserver in WSL 2 is typically the
                            # Windows host IP on the virtual network.
                            # If it's 172.x.x.x it's the vEthernet
                            # adapter, not the home network.
                            return ".".join(octets[:3])
    except OSError:
        pass
    return None


def _annotate_trust(printers: list[DiscoveredPrinter]) -> None:
    """Mark each printer as trusted or untrusted based on the config whitelist."""
    try:
        from kiln.cli.config import get_trusted_printers

        trusted = get_trusted_printers()
    except Exception as exc:
        # Config may not be available in all environments.
        logger.debug("Failed to load trusted printers config: %s", exc)
        return

    for p in printers:
        if p.host in trusted:
            p.trusted = True


def _deduplicate(
    printers: list[DiscoveredPrinter],
) -> list[DiscoveredPrinter]:
    """Remove duplicate printers, preferring the entry with more detail.

    Deduplicates by (host, port). When two entries share the same key,
    the one with ``api_available=True`` wins, then the one whose type is
    known; otherwise the first one encountered is kept.  An entry of unknown
    type is dropped when its host is listed as a printer that answered.
    """
    seen: dict[tuple[str, int], DiscoveredPrinter] = {}
    for p in printers:
        key = (p.host, p.port)
        existing = seen.get(key)
        if existing is None or _detail(p) > _detail(existing):
            seen[key] = p
        # else keep existing

    known = {p.host for p in seen.values() if _detail(p) == (True, True)}
    return [p for p in seen.values() if p.printer_type != "unknown" or p.host not in known]


def _detail(p: DiscoveredPrinter) -> tuple[bool, bool]:
    return p.api_available, p.printer_type != "unknown"
