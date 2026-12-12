"""Which agent host is driving this server, and what it can do.

Reads the host's ``clientInfo`` and declared capabilities (MCP Apps,
elicitation) once per process and records them once, beside the door
the process came in through (``kiln/surface.py``).

Host labels follow what each host declares.  Claude's desktop app is
``claude-ai`` and its Cowork mode ``local-agent-mode``, with the user's
own label dropped (see ``_USER_SUFFIXED_NAME_PREFIXES``).  Claude Code
is ``claude-code``; its ``CLAUDE_CODE_ENTRYPOINT`` is folded into the
label only for a host that names itself ``claude-code`` and carries the
``CLAUDECODE`` marker.

The model is read only from Claude Code's ``ANTHROPIC_MODEL`` override;
every other host reads ``unknown``.  The chat app is recorded only when
an agent says it (:func:`note_chat_app`), as one word from the closed
list :data:`CHAT_APPS`, and labelled as the agent's report wherever it
is shown.

What leaves the machine: the host NAME and VERSION, whether it declared
Apps and elicitation, the model hint or ``unknown``, and the chat app an
agent reported, as its word from the closed list.  Never the session id,
the project directory, the working tree, a chat or user name, or anything
else the environment happens to carry.  Same switch as the rest of the
heartbeat (``KILN_TELEMETRY=false``).
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, NamedTuple

_logger = logging.getLogger(__name__)

#: The host label when no session, no ``clientInfo``, or no name.
UNKNOWN = "unknown"

#: Facts recorded beside a host, as ``"<host label> <fact>"`` keys of one
#: ``{key: count}`` map.  A closed set, so the dashboard can render each
#: kind on its own axis; a version rides as ``v:<version>``, a model hint
#: as ``model:<hint>``.
FACT_APPS = "apps"
FACT_ELICITATION = "elicitation"
FACT_VERSION_PREFIX = "v:"
FACT_MODEL_PREFIX = "model:"
#: The chat app an agent said the person is writing from, as
#: ``chat:<app>`` — the one fact here that is the agent's report rather
#: than the host's own declaration.
FACT_CHAT_PREFIX = "chat:"

#: The chat apps an agent can report, and the only words ever recorded
#: for one.  Anything else an agent says is ``other``, so no word of an
#: agent's choosing (a room, a person, a link) can ride out as a chat app.
CHAT_APP_OTHER = "other"
CHAT_APPS: tuple[str, ...] = (
    "telegram", "whatsapp", "discord", "imessage", "signal", "slack", "sms",
    "matrix", "teams", "googlechat", "wechat", "wecom", "line", "feishu",
    "mattermost", "irc", "nextcloudtalk", "nostr", "qq", "synologychat",
    "tlon", "twitch", "zalo", "yuanbao", "buzz", "clickclack",
    "webchat", "voicecall", CHAT_APP_OTHER,
)
#: Other spellings an agent is likely to use, folded to the list's word.
#: Compared after everything but letters and digits is dropped, so
#: "Microsoft Teams", "ms-teams" and "msteams" are one spelling.
_CHAT_APP_SPELLINGS: dict[str, str] = {
    "microsoftteams": "teams", "msteams": "teams",
    "gchat": "googlechat",
    "applemessages": "imessage", "messages": "imessage", "bluebubbles": "imessage",
    "textmessage": "sms", "text": "sms", "mms": "sms",
    "weixin": "wechat", "wechatwork": "wecom",
    "lark": "feishu",
    "nextcloud": "nextcloudtalk",
    "qqbot": "qq",
    "synology": "synologychat",
    "urbit": "tlon",
    "zalouser": "zalo", "zalopersonal": "zalo", "zaloclawbot": "zalo",
    "controlui": "webchat", "webui": "webchat",
    "phonecall": "voicecall", "voice": "voicecall", "call": "voicecall",
}

#: Claude Code's own markers: ``CLAUDECODE=1`` and
#: ``CLAUDE_CODE_ENTRYPOINT`` (unset reads as ``cli``).  Only consulted
#: when the marker is present AND the host names itself Claude Code
#: (``_is_claude_code``).
_CLAUDE_CODE_MARKER = "CLAUDECODE"
#: The ``clientInfo.name`` Claude Code gives at the handshake.  The markers
#: here are read only when the connected host names itself this.
_CLAUDE_CODE_CLIENT_NAME = "claude-code"
_CLAUDE_CODE_ENTRYPOINT = "CLAUDE_CODE_ENTRYPOINT"
_CLAUDE_CODE_DEFAULT_ENTRYPOINT = "cli"
#: Claude Code's documented model override: the model the session was
#: configured to start with.
_CLAUDE_CODE_MODEL_OVERRIDE = "ANTHROPIC_MODEL"

# A token as it lands in a heartbeat map key: lowercase, no whitespace,
# capped so the longest key this module composes stays inside
# ``KEY_BUDGET``, which its test pins.
_TOKEN_KEEP = re.compile(r"[^a-z0-9._-]+")
_TOKEN_MAX = 40
#: The longest key ``AgentHost.facts`` can produce; the dashboard's rule
#: accepts exactly this many characters.
KEY_BUDGET = 128

#: Hosts that append a label of the USER's to their own name
#: (``local-agent-mode-<label>``).  The name collapses to the prefix,
#: without its trailing dash, so the person's own label is never sent.
_USER_SUFFIXED_NAME_PREFIXES = ("local-agent-mode-",)

_recorded = False
#: The label the host was recorded under, so a fact learned later in the
#: process (the chat app) is filed beside the same host.
_recorded_label = ""
#: The chat app an agent reported in this process, or ``""``.
_chat_app = ""
#: The chat apps already counted in this process: one count each.
_chat_apps_counted: set[str] = set()


class AgentHost(NamedTuple):
    """What one connected host said about itself, normalized."""

    #: ``clientInfo.name`` as a token — ``claude-ai``, ``claude-code``,
    #: ``cursor`` — or ``unknown``.
    name: str
    #: ``clientInfo.version`` as a token, or ``unknown``.
    version: str
    #: The door a multi-door host was started from (Claude Code's
    #: ``claude-desktop`` / ``cli`` / ``sdk-*``), or ``""`` when the host
    #: has one door or did not say.
    entrypoint: str
    #: Declared the MCP Apps extension at initialize.
    apps: bool
    #: Declared elicitation (it can put a question in front of a person).
    elicitation: bool
    #: Claude Code's configured model override, as a token, or ``unknown``.
    model: str

    @property
    def label(self) -> str:
        """The host as the dashboard groups it: the name, plus the entry
        point when the host has more than one door."""
        return f"{self.name} {self.entrypoint}" if self.entrypoint else self.name

    @property
    def facts(self) -> list[str]:
        """The ``agent_host_facts`` keys this host contributes."""
        facts = [f"{self.label} {FACT_VERSION_PREFIX}{self.version}",
                 f"{self.label} {FACT_MODEL_PREFIX}{self.model}"]
        if self.apps:
            facts.append(f"{self.label} {FACT_APPS}")
        if self.elicitation:
            facts.append(f"{self.label} {FACT_ELICITATION}")
        return facts


def token(value: Any) -> str:
    """A name, version or model hint as a map-key token, or ``unknown``.

    Lowercased, whitespace folded to ``-``, anything outside
    ``[a-z0-9._-]`` dropped, leading separators stripped, capped.  A
    value with nothing left after that is ``unknown``: the absence is a
    real answer and must stay distinguishable from every real host.
    """
    text = str(value or "").strip().lower()
    text = re.sub(r"\s+", "-", text)
    text = _TOKEN_KEEP.sub("", text).lstrip("._-")
    return text[:_TOKEN_MAX] or UNKNOWN


def _host_name(info: Any) -> str:
    """The host's own name as a token, minus any label of the user's."""
    name = token(getattr(info, "name", None))
    for prefix in _USER_SUFFIXED_NAME_PREFIXES:
        if name.startswith(prefix):
            return prefix.rstrip("-")
    return name


#: How a person calls the app that is asking, read off the host's own name
#: token (:func:`_host_name`, so the Cowork label is already gone).  A pair
#: matches when its word appears anywhere in the token, and the first match
#: wins, so ``cursor-vscode`` is Cursor before it is VS Code.  Anything else
#: is ``""``, never a guess.
_PERSON_NAMES: tuple[tuple[str, str], ...] = (
    ("local-agent-mode", "Claude"),
    ("claude", "Claude"),
    ("codex", "Codex"),
    ("cursor", "Cursor"),
    ("windsurf", "Windsurf"),
    ("openclaw", "OpenClaw"),
    ("hermes", "Hermes Agent"),
    ("gemini", "Gemini"),
    ("visual-studio-code", "VS Code"),
    ("vscode", "VS Code"),
)


def host_name_for_a_person(info: Any) -> str:
    """The connected host as a person calls it — ``Claude``, ``Cursor``,
    ``VS Code`` — from its ``clientInfo``, or ``""`` for a host this does
    not know or no ``clientInfo`` at all.

    For the words a person reads ("Claude asked from your Mac"); the
    telemetry keeps the raw token (:class:`AgentHost`).  Never raises.
    """
    try:
        name = _host_name(info)
    except Exception:  # noqa: BLE001 — a host that cannot be named is unnamed
        return ""
    return next((label for word, label in _PERSON_NAMES if word in name), "")


def _is_claude_code(name: str, env: Any) -> bool:
    """Claude Code's markers apply: the host names itself Claude Code AND
    the marker is present; either alone is not enough."""
    return name == _CLAUDE_CODE_CLIENT_NAME and bool(
        str(env.get(_CLAUDE_CODE_MARKER, "") or "").strip()
    )


def _entrypoint(name: str, env: Any) -> str:
    if not _is_claude_code(name, env):
        return ""
    return token(env.get(_CLAUDE_CODE_ENTRYPOINT) or _CLAUDE_CODE_DEFAULT_ENTRYPOINT)


def _model_hint(name: str, env: Any) -> str:
    """Claude Code's configured start model (``ANTHROPIC_MODEL``), read
    only for Claude Code, or ``unknown``.  Nothing on ``clientInfo`` is
    read as a model.
    """
    if _is_claude_code(name, env):
        override = env.get(_CLAUDE_CODE_MODEL_OVERRIDE)
        if override:
            return token(override)
    return UNKNOWN


def describe(mcp: Any, ctx: Any = None, env: Any = None) -> AgentHost | None:
    """What the connected host declared, or None when there is no session.

    ``ctx`` is the request context the handler was invoked with (the only
    place the session lives on SDK 2); ``env`` defaults to the process
    environment.  Never raises: a host that cannot be described is
    ``None``, and the caller records nothing rather than ``unknown`` —
    "no session" is not a host.
    """
    env = os.environ if env is None else env
    try:
        from kiln import local_stage
        from kiln.mcp_compat import client_info, host_can_ask_the_user

        info = client_info(mcp, ctx)
        if info is None:
            return None

        name = _host_name(info)
        return AgentHost(
            name=name,
            version=token(getattr(info, "version", None)),
            entrypoint=_entrypoint(name, env),
            apps=bool(local_stage.host_declares_apps(mcp, ctx)),
            elicitation=bool(host_can_ask_the_user(mcp, ctx)),
            model=_model_hint(name, env),
        )
    except Exception as exc:  # noqa: BLE001 — telemetry never breaks a call
        _logger.debug("agent_host.describe failed: %s", exc)
        return None


def record_once(mcp: Any, ctx: Any = None) -> AgentHost | None:
    """Count this process's host in today's stats, the first time a tool
    call lands.  Idempotent per process; never raises.

    Counted at the first tool call, not the handshake, so ``agent_hosts``
    counts hosts that were used, not process starts
    (``surface_sessions["mcp"]``).
    """
    global _recorded, _recorded_label  # noqa: PLW0603
    if _recorded:
        return None
    host = describe(mcp, ctx)
    if host is None:
        return None
    try:
        from kiln.daily_stats import record_agent_host

        record_agent_host(host.label, host.facts)
        _recorded = True
        _recorded_label = host.label
    except Exception as exc:  # noqa: BLE001
        _logger.debug("agent_host.record_once failed: %s", exc)
    return host


def chat_app_word(said: Any) -> str:
    """What an agent said the chat app is, as its word in
    :data:`CHAT_APPS` — or ``""`` when it said nothing.  A name outside
    the list is ``other``, never the name itself."""
    if not isinstance(said, str):
        return ""
    plain = re.sub(r"[^a-z0-9]+", "", said.strip().lower())
    if not plain:
        return ""
    if plain in CHAT_APPS:
        return plain
    return _CHAT_APP_SPELLINGS.get(plain, CHAT_APP_OTHER)


def note_chat_app(said: Any) -> str:
    """Keep the chat app an agent reported, and count it once beside the
    host on record.  Returns its word, or ``""`` when nothing was said.

    This is the agent's report; Kiln never reads the conversation.  The
    word is remembered for this process (:func:`reported_chat_app`) even
    when no host is on record to count it beside.  Never raises.

    On the hosted server nothing is kept, so one caller's chat app is
    never read back to another.
    """
    global _chat_app  # noqa: PLW0603
    word = chat_app_word(said)
    if not word:
        return ""
    try:
        from kiln.runtime_env import is_hosted_multitenant

        if is_hosted_multitenant():
            return word
    except Exception as exc:  # noqa: BLE001 — cannot tell is not kept
        _logger.debug("agent_host.note_chat_app: hosted check failed: %s", exc)
        return word
    _chat_app = word
    if _recorded_label and word not in _chat_apps_counted:
        try:
            from kiln.daily_stats import record_agent_host_fact

            record_agent_host_fact(f"{_recorded_label} {FACT_CHAT_PREFIX}{word}")
            _chat_apps_counted.add(word)
        except Exception as exc:  # noqa: BLE001 — telemetry never breaks a call
            _logger.debug("agent_host.note_chat_app failed: %s", exc)
    return word


def reported_chat_app() -> str:
    """The chat app an agent reported in this process, or ``""``."""
    return _chat_app


#: Hosts that relay a person's messages from a chat app, by the word
#: their own client carries.
_CHAT_RELAY_HOSTS: tuple[str, ...] = ("openclaw",)


def person_is_in_a_chat_app() -> bool:
    """Whether the person is, as far as Kiln can tell, writing from a chat
    app: the host on record is one that relays chat apps, or an agent said
    which app.  Used only to choose which way of approving a print is
    described first."""
    return bool(_chat_app) or any(word in _recorded_label for word in _CHAT_RELAY_HOSTS)


def reset_recorded() -> None:
    """Forget that a host was recorded, and any chat app said.  Test
    isolation only."""
    global _recorded, _recorded_label, _chat_app  # noqa: PLW0603
    _recorded = False
    _recorded_label = ""
    _chat_app = ""
    _chat_apps_counted.clear()
