"""Where a sentence is read: in a chat, or at a terminal.

A sentence a person reads in a chat says what happened and what to say
next.  It names no command, no tool and no setting: what an assistant needs
in order to act travels beside it, in a field of its own.  At a terminal
the same sentence may name the command to type, since that is where the
person is.  A builder of such a sentence is told which of the two it is
writing for by the door that calls it, and picks with :func:`worded`.
"""

from __future__ import annotations

__all__ = ["CHAT", "SURFACES", "TERMINAL", "worded"]

#: A tool's reply, read in a chat.
CHAT = "reply"
#: The output of a command typed at a terminal.
TERMINAL = "terminal"
SURFACES = (CHAT, TERMINAL)


def worded(surface: str, *, chat: str, terminal: str) -> str:
    """*terminal* at a terminal, *chat* anywhere else."""
    return terminal if surface == TERMINAL else chat
