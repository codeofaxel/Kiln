"""A camera address a printer lists, as this computer reaches it.

The software on a printer writes its cameras' addresses from its own side: an
address may name no machine at all, or name the printer ``localhost``.  Neither
is read as this computer, unless this computer is the printer's own.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from urllib.parse import urlsplit, urlunsplit

from kiln.printers.base import CameraStreamError, camera_request

_NAMES_A_MACHINE = re.compile(r"\w+://[^/]+")


def names_a_machine(address: str) -> bool:
    """Whether *address* says which machine it is on, rather than only a path."""
    return bool(_NAMES_A_MACHINE.match(address))


def is_the_machine_itself(host: str | None) -> bool:
    """Whether *host* is what a machine calls itself, in any spelling a connection accepts.

    ``localhost``, ``127.0.0.1``, ``127.1``, ``0.0.0.0`` and ``[::1]`` all are.
    """
    name = (host or "").strip("[]").rstrip(".").lower()
    if name == "localhost" or name.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        try:
            address = ipaddress.ip_address(socket.inet_aton(name))
        except (OSError, ValueError):
            return False
    address = getattr(address, "ipv4_mapped", None) or address
    return address.is_loopback or address.is_unspecified


def is_this_computer(host: str | None) -> bool:
    """Whether *host* is an address of the computer Kiln is running on."""
    try:
        places = socket.getaddrinfo((host or "").strip("[]"), 0, type=socket.SOCK_DGRAM)
    except (OSError, UnicodeError):
        return False
    for family, kind, protocol, _name, address in places:
        try:
            with socket.socket(family, kind, protocol) as mine:
                mine.bind(address)      # only an address of its own can be taken; nothing is sent
            return True
        except OSError:
            continue
    return False


def in_an_address(host: str | None) -> str:
    """*host* as an address spells it: an IPv6 one in brackets."""
    bare = (host or "").strip("[]")
    return f"[{bare}]" if ":" in bare else bare


def from_here(address: str, printer: str) -> str:
    """*address*, which names a machine, with the *printer*'s own host where it names ``localhost``.

    The machine judged is the one a connection would reach.  Left as it is
    when that is another machine, when Kiln runs on the printer's own
    computer, and when it cannot be read.
    """
    try:
        asked, home = camera_request(address), camera_request(printer)
    except CameraStreamError:
        return address
    if not is_the_machine_itself(asked.host) or is_the_machine_itself(home.host) or is_this_computer(home.host):
        return address
    parts = urlsplit(asked.request.url)
    login, at, _machine = parts.netloc.rpartition("@")
    port = "" if parts.port is None else f":{parts.port}"
    return urlunsplit(parts._replace(netloc=f"{login}{at}{in_an_address(home.host)}{port}"))
