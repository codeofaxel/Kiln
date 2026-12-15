"""Generation services Kiln does not make shapes with, and what a caller who names one is told.

Every door that turns a service name into a generation provider asks
:func:`refuse_retired` first: the MCP tools through
:func:`kiln.server._get_generation_provider`, the make doors through
:func:`kiln.front_door.provider_or_handoff` (which hands the make back with
the sentence leading), the terminal's ``kiln generate`` family and the
original-design loop.  So a retired name gets one answer at every door, and
the answer names the keyless way to make the shape.

A retired service's key can still be set on a person's computer;
:func:`retired_key_note` says the sentence wherever Kiln lists or picks the
services it can use, so the key is never ignored without a word.
"""

from __future__ import annotations

import os

from kiln.front_door import FALLBACK_LOOP, FRONT_DOOR
from kiln.generation.base import GenerationError

#: The code a retired service's refusal carries.
RETIRED_CODE = "PROVIDER_RETIRED"

def _no_longer_made_with(service: str) -> str:
    """The sentence a caller who names the retired *service* is told.

    It names the keyless doors by :mod:`kiln.front_door`'s own constants.
    """
    return (
        f"Kiln no longer makes shapes with {service}; your own AI app can make this shape "
        f"through Kiln with no key: it writes the OpenSCAD and `{FRONT_DOOR}` builds it "
        f"(`{FALLBACK_LOOP}` on an install without `{FRONT_DOOR}`)."
    )


#: A retired service's name, as a caller types it, and the one sentence
#: they are told.
RETIRED_PROVIDERS: dict[str, str] = {
    "gemini": _no_longer_made_with("Gemini"),
    "stability": _no_longer_made_with("Stability AI"),
}

#: The setting each retired service's key was read from.
RETIRED_KEY_ENV: dict[str, str] = {
    "gemini": "KILN_GEMINI_API_KEY",
    "stability": "KILN_STABILITY_API_KEY",
}


def retired_sentence(name: str | None) -> str | None:
    """What a caller who names *name* is told, or ``None`` when it is not retired."""
    return RETIRED_PROVIDERS.get((name or "").strip().lower())


def refuse_retired(name: str | None) -> None:
    """Refuse *name* when it is a retired service; otherwise return ``None``.

    :raises GenerationError: with code :data:`RETIRED_CODE` and the service's
        sentence as its message.
    """
    sentence = retired_sentence(name)
    if sentence is not None:
        raise GenerationError(sentence, code=RETIRED_CODE)


def retired_keys_set() -> list[str]:
    """The retired services whose key is still set on this computer."""
    return [name for name, env in RETIRED_KEY_ENV.items() if os.environ.get(env, "").strip()]


def retired_key_note() -> str:
    """The sentence of each retired service whose key is still set here, or ``""``."""
    return " ".join(RETIRED_PROVIDERS[name] for name in retired_keys_set())


__all__ = [
    "RETIRED_CODE",
    "RETIRED_KEY_ENV",
    "RETIRED_PROVIDERS",
    "refuse_retired",
    "retired_key_note",
    "retired_keys_set",
    "retired_sentence",
]
