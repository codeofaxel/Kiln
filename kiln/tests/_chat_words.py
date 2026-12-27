"""What a sentence read in a chat may not carry: a command, a tool's name or
an input's name.  What an assistant needs in order to act travels beside the
sentence, in a field of its own."""

from __future__ import annotations

import re
from functools import cache


@cache
def _tool_names() -> frozenset[str]:
    import kiln.server as srv

    return frozenset(tool.name for tool in srv.mcp._tool_manager.list_tools() if "_" in tool.name)


def reads_as_chat(sentence: str) -> None:
    """Assert *sentence* is one a person may read in a chat."""
    assert "kiln " not in sentence.replace("Kiln ", ""), f"a terminal command: {sentence}"
    marked = re.findall(r"`([^`]+)`", sentence)
    assert not [m for m in marked if "_" in m or " " in m], f"a command or an input in backticks: {sentence}"
    named = sorted(name for name in _tool_names() if re.search(rf"\b{re.escape(name)}\b", sentence))
    assert not named, f"a tool named in a sentence: {named}: {sentence}"
    for told in ("Pass ", "pass exactly", "pass their", "call `", "Ask the person"):
        assert told not in sentence, f"an instruction to the assistant ({told!r}): {sentence}"
