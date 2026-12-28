"""Which certificates Kiln trusts when it connects to a server on the internet.

The bridge's connections, Kiln's ``urllib`` calls to its own servers and to
public sites, and the pictures it fetches check the certificate against two
lists together: the one this computer keeps, and the one the ``certifi``
package carries.  Kiln's ``requests`` and ``httpx`` calls do not come through
here and use the ``certifi`` list alone.  On Windows, Python sees only the certificates the
computer already holds: a missing one is not fetched, and an expired copy can
stand where a current one is needed.  With both lists a current copy is found,
and a certificate a workplace added to the computer still counts.

The check itself is always on: the certificate must be current, signed by
someone on the lists, and made out to the server's own name.

Not for a printer or a camera on the person's own network, which signs its own
certificate: each adapter holds its own rule for that.
"""

from __future__ import annotations

import logging
import ssl
import threading
import urllib.request
from typing import Any
from urllib.parse import urlsplit

_logger = logging.getLogger(__name__)

_opener_lock = threading.Lock()
_opener_installed = False


def _bundled_list() -> str:
    """The file the ``certifi`` package keeps its certificates in."""
    import certifi

    return certifi.where()


def web_context() -> ssl.SSLContext:
    """A checking TLS context that trusts this computer's list and the bundled one.

    A list that cannot be read is left out, with a warning, and the other one
    is used alone.  With neither, this raises: a context never skips the check.
    """
    try:
        context = ssl.create_default_context()
    except OSError as exc:  # ssl.SSLError is an OSError
        _logger.warning("This computer's certificate list could not be read; using the bundled one: %s", exc)
        context = ssl.create_default_context(cafile=_bundled_list())
    else:
        try:
            context.load_verify_locations(cafile=_bundled_list())
        except (ImportError, OSError) as exc:
            _logger.warning("The bundled certificate list could not be read; using this computer's own: %s", exc)
    context.set_alpn_protocols(["http/1.1"])
    return context


def socket_tls(url: str) -> dict[str, ssl.SSLContext]:
    """The TLS argument for a websocket to *url*: none for a plain ``ws://`` one."""
    return {"ssl": web_context()} if urlsplit(url).scheme.lower() == "wss" else {}


def urlopen(request: urllib.request.Request, *, timeout: float) -> Any:
    """``urllib.request.urlopen``, trusting :func:`web_context`'s lists.

    The first call makes that context the one ``urllib`` uses in this process.
    """
    global _opener_installed
    with _opener_lock:
        if not _opener_installed:
            urllib.request.install_opener(
                urllib.request.build_opener(urllib.request.HTTPSHandler(context=web_context()))
            )
            _opener_installed = True
    return urllib.request.urlopen(request, timeout=timeout)


def certificate_refusal(exc: BaseException | None) -> str:
    """Why the server's certificate was not accepted, in the checker's words, or
    ``""`` when *exc* is some other failure.  Looks through what *exc* wraps."""
    seen: set[int] = set()
    while isinstance(exc, BaseException) and id(exc) not in seen:
        if isinstance(exc, ssl.SSLCertVerificationError):
            return exc.verify_message or str(exc)
        seen.add(id(exc))
        reason = getattr(exc, "reason", None)
        exc = reason if isinstance(reason, BaseException) else exc.__cause__ or exc.__context__
    return ""


def certificate_words(url: str, why: str = "") -> list[str]:
    """What a person is told when the certificate at *url* is not accepted: the
    fact, *why* in the checker's words when known, then what to try."""
    from kiln.cli_command import kiln_command

    host = urlsplit(url).hostname or "Kiln's servers"
    return [
        f"This computer couldn't confirm the security certificate of Kiln's servers ({host}), "
        "so Kiln doesn't connect to them.",
        *([f"The check said: {why}."] if why else []),
        "First check that the date and time on this computer are right.",
        "If they are, an antivirus program or a work network that inspects secure connections may be "
        f"in the way: add {host} to the addresses it leaves alone, or ask whoever runs the network.",
        f"If it still doesn't connect, run `{kiln_command('doctor --bug-report')}` and send Kiln the report.",
    ]
