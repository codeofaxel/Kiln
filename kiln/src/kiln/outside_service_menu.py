"""Which make tools an agent is shown when no outside 3D service is attached.

Kiln makes parts with no API key.  An outside text-to-3D service is an extra
a person may attach with their own key.  The tools that exist only to drive
such a service are left off the tool list while no key is attached, so an
agent is never shown a door it would have to explain a key for.  They stay
registered: a call by name still answers, with the keyless handoff
(:func:`kiln.front_door.no_key_handoff`), so a script or an older client that
names one keeps working.

One rule, read by every surface that lists tools or names these doors:
the ``tools/list`` answer, Kiln's own agent loop, the skill manifest, the
onboarding steps and the design advisor.
"""

from __future__ import annotations

import os
from typing import Any

#: The tools that exist to drive an outside 3D service.
OUTSIDE_SERVICE_TOOLS: frozenset[str] = frozenset(
    {
        "list_generation_providers",
        "generate_model",
        "generate_model_from_image",
        "generate_model_with_provider",
        "generate_and_print",
        "generation_status",
        "await_generation",
        "download_generated_model",
    }
)


def key_attached() -> bool:
    """Whether the person has attached a key for any outside 3D service.

    Read each time it is asked, from the same settings the providers read,
    so a key attached while Kiln runs shows the tools at the next listing.
    """
    from kiln.generation.registry import _ENV_PROVIDER_MAP

    return any(os.environ.get(name, "").strip() for name in _ENV_PROVIDER_MAP)


def shown(name: str) -> bool:
    """Whether the tool *name* belongs on the list an agent is shown."""
    return key_attached() or name not in OUTSIDE_SERVICE_TOOLS


def _tool_name(tool: Any) -> str:
    if isinstance(tool, dict):
        return str(tool.get("name", ""))
    return str(getattr(tool, "name", ""))


def leave_off_without_a_key(tools: list[Any]) -> None:
    """``tools/list`` mutator: drop the outside-service tools, in place,
    while no key is attached.  With a key attached the list is untouched."""
    if key_attached():
        return
    tools[:] = [tool for tool in tools if _tool_name(tool) not in OUTSIDE_SERVICE_TOOLS]


def install(mcp: Any) -> bool:
    """Attach the rule to the one ``tools/list`` door of *mcp*."""
    from kiln.mcp_compat import wrap_list_tools_result

    return wrap_list_tools_result(mcp, leave_off_without_a_key)
