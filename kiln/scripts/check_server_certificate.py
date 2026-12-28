"""Does this computer accept the certificate of Kiln's servers, the way the bridge checks it?

Makes one secure connection to the bridge's own address for each way of
checking, sends nothing over it, and prints what each said:

* the bridge's way (:func:`kiln.web_trust.socket_tls`), the only one that can
  fail this script;
* Python's own default, which trusts only the certificates already on this
  computer, printed for comparison;
* both again with the stricter rules Python 3.13 and later turn on.

A try that cannot reach the servers prints SKIPPED and ends the run, which
passes unless the bridge's way was refused before it.
"""

from __future__ import annotations

import platform
import socket
import ssl
import sys
from urllib.parse import urlsplit

from kiln.bridge_client import _DEFAULT_RELAY_URL
from kiln.web_trust import certificate_refusal, socket_tls

TIMEOUT_S = 15


def _stricter(context: ssl.SSLContext) -> ssl.SSLContext:
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN | ssl.VERIFY_X509_STRICT
    return context


def _refusal(host: str, port: int, context: ssl.SSLContext) -> str:
    """Why *context* does not accept the server's certificate; ``""`` when it does."""
    if not (context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED):
        return "this way of checking does not check"
    try:
        with (
            socket.create_connection((host, port), timeout=TIMEOUT_S) as plain,
            context.wrap_socket(plain, server_hostname=host),
        ):
            return ""
    except ssl.SSLCertVerificationError as exc:
        return certificate_refusal(exc) or "refused"


def main() -> int:
    address = urlsplit(_DEFAULT_RELAY_URL)
    host, port = address.hostname or "", address.port or 443
    print(f"{platform.platform()}, Python {platform.python_version()}, {ssl.OPENSSL_VERSION}, {host}:{port}")

    bridge = socket_tls(_DEFAULT_RELAY_URL)["ssl"]
    ways = (
        ("the bridge", bridge),
        ("Python's default", ssl.create_default_context()),
        ("the bridge, Python 3.13 rules", _stricter(socket_tls(_DEFAULT_RELAY_URL)["ssl"])),
        ("Python's default, Python 3.13 rules", _stricter(ssl.create_default_context())),
    )
    failed = False
    for name, context in ways:
        try:
            why = _refusal(host, port, context)
        except OSError as exc:
            print(f"SKIPPED  {name}: no secure connection to {host} could be made from here ({exc})")
            break
        print(f"{'REFUSED ' if why else 'ACCEPTED'} {name}{f': {why}' if why else ''}")
        failed = failed or bool(why and context is bridge)
    if failed:
        print("FAILED: the bridge does not accept the certificate of Kiln's servers on this computer.")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
