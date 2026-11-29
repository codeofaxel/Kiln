"""A setting left as an unfilled template placeholder is treated as unset.

Some MCP hosts launch Kiln from a manifest whose environment block maps a
form field to a variable (``"KILN_PRINTER_TYPE": "${user_config.printer_type}"``).
When the person leaves an optional field blank, the host can pass the
template text itself through as the value.  Read as written, that text is a
printer host Kiln tries to connect to, a printer type no adapter knows, an
API key, or a model name reported in usage counts.

So the rule is made once, at the import of :mod:`kiln`, before any module
reads its settings: every ``KILN_*`` variable whose whole value is a
``${...}`` placeholder is removed from this process's environment.  Every
reader then sees the setting as unset and takes its own default, whether it
reads at import time, at call time, or in a child process Kiln starts.

What it leaves alone: variables outside the ``KILN_`` namespace (they belong
to other programs), an empty value (an empty setting can mean "off" for a
switch whose default is on), and a value that merely contains ``${`` among
other text.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import MutableMapping

logger = logging.getLogger(__name__)

#: The namespace this rule applies to.
PREFIX = "KILN_"

_PLACEHOLDER = re.compile(r"^\s*\$\{[^{}]*\}\s*$")


def is_unfilled_placeholder(value: str | None) -> bool:
    """Whether *value* is, in full, a ``${...}`` template nobody filled in."""
    return bool(value) and bool(_PLACEHOLDER.match(value))


def drop_unfilled_placeholders(
    environ: MutableMapping[str, str] | None = None,
) -> list[str]:
    """Remove every ``KILN_*`` variable holding only a placeholder.

    Returns the names removed, sorted.  Values are never logged: a
    placeholder stands where a secret would have been.
    """
    env = os.environ if environ is None else environ
    dropped = sorted(
        name
        for name, value in list(env.items())
        if name.startswith(PREFIX) and is_unfilled_placeholder(value)
    )
    for name in dropped:
        env.pop(name, None)
    if dropped:
        logger.info(
            "Kiln is treating these settings as not set, because each was "
            "left as a blank form field: %s",
            ", ".join(dropped),
        )
    return dropped
