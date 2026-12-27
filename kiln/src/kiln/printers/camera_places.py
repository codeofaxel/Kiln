"""A camera address a printer lists, as this computer reaches it.

The software on a printer writes its cameras' addresses from its own side: an
address may name no machine at all, or name the printer ``localhost``.
"""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit, urlunsplit

_NAMES_A_MACHINE = re.compile(r"\w+://[^/]+")


def names_a_machine(address: str) -> bool:
    """Whether *address* says which machine it is on, rather than only a path."""
    return bool(_NAMES_A_MACHINE.match(address))


def is_the_machine_itself(host: str | None) -> bool:
    """Whether *host* is what a machine calls itself (``localhost``, ``127.0.0.1``)."""
    if not host or host == "localhost" or host.endswith(".localhost"):
        return bool(host)
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def in_an_address(host: str | None) -> str:
    """*host* as an address spells it: an IPv6 one in brackets."""
    return f"[{host}]" if ":" in (host or "") else host or ""


def from_here(address: str, printer: str) -> str:
    """*address*, which names a machine, with the *printer*'s own host where it names ``localhost``.

    Left as it is when it names another machine, when Kiln reaches the
    printer by ``localhost`` too, and when it cannot be read.
    """
    try:
        home, named = urlsplit(printer), urlsplit(address)
        port = f":{named.port}" if named.port else ""
    except ValueError:
        return address
    if not is_the_machine_itself(named.hostname) or is_the_machine_itself(home.hostname):
        return address
    login, at, _machine = named.netloc.rpartition("@")
    return urlunsplit(named._replace(netloc=f"{login}{at}{in_an_address(home.hostname)}{port}"))
