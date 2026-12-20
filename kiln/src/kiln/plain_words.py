"""The words a person is shown when Kiln refuses or fails: plain, never Kiln's own.

A reply's person-facing fields (:data:`PERSON_FIELDS`) are read by the person,
often relayed word for word by their agent: what happened, what still works,
and what to do next, in everyday words.  The exact technical text an agent or
a developer needs (an exception, a parameter, an internal reason) goes in the
reply's ``detail`` field, which no person is shown.

:func:`technical_words` names the words that do not belong in a sentence a
person reads.  A name a person is meant to type or copy stands in backticks
(`kiln setup`, `design_id`) and is not judged; the rest of the sentence is.
"""

from __future__ import annotations

import re
from typing import Any

#: The fields of a reply a person reads.  ``remedy`` may be a sentence or a
#: ``{"message": ...}`` block; ``error`` may be a sentence or a block with one.
PERSON_FIELDS = ("error", "message", "note", "warning", "hint", "remedy", "reason", "suggestion")
#: Where the technical text goes instead.
DETAIL_FIELD = "detail"

#: What each pattern catches, by the name a finding reports.
_TECHNICAL: tuple[tuple[str, str], ...] = (
    ("a raw error", r"\b(?:Traceback|Errno|NoneType|stack ?trace)\b|\[Errno|object has no attribute|"
                    r"unexpected keyword argument|positional arguments?\b|not subscriptable|not callable|"
                    r"invalid literal for|unsupported operand|No module named|line \d+ column \d+|\(char \d+\)|<class '|"
                    r"\b0x[0-9a-fA-F]{4,}\b"),
    ("an exception name", r"\b[A-Z][A-Za-z]*(?:Error|Exception)\b"),
    # "None of the attempts worked" is English; a bare None is Python's.
    ("a code value", r"\b(?:None(?! of\b)|True|False|null|undefined|NaN)\b"),
    ("a code call", r"\b[A-Za-z_][A-Za-z0-9_.]*\(\)"),
    ("a code name", r"\b[a-z][a-z0-9]*_[a-z0-9_]+\b"),
    ("a programmer's word", r"\b(?:kwargs?|argv|stdout|stderr|subprocess|payload|endpoint|schema|"
                            r"serializ\w*|deserializ\w*|regex|dict|bool|enum|struct|runtime)\b"),
    ("a CAD internal", r"\b(?:B-rep|BRep|analytic|faceted|transpil\w*|tessellat\w*|CSG|kernel)\b"),
    ("a server word", r"\b(?:HTTP ?[1-5]\d\d|status:? ?[1-5]\d\d|[45]\d\d (?:Client|Server) Error|status code|"
                      r"tenant|dispatch\w*|sha256|SHA-256|JSON|JWT|RPC)\b"),
    # Python's printed form of a list, set, tuple or dict of words: say the
    # items with :func:`listed` instead.
    ("a printed list", r"""\[\s*['"][^'"\n]*['"]\s*[,\]]|\{\s*['"][^'"\n]*['"]\s*[,:}]|\(\s*['"][^'"\n]*['"]\s*,"""),
)
_PATTERNS = tuple((name, re.compile(rx)) for name, rx in _TECHNICAL)
#: Text a person is meant to type or copy, which is not judged.
_QUOTED = re.compile(r"`[^`]*`")
#: Web addresses, file names and a template's slots (``{name}``,
#: ``%(name)s``) are names, not wording.
_NAMES = re.compile(
    r"https?://\S+|\b[\w.-]+\.(?:com|ai|io|stl|3mf|step|stp|gcode|scad|obj|png|svg)\b|"
    r"\{[A-Za-z_][\w.\[\]'\"]*(?:![rsa])?(?::[^{}]*)?\}|%\([A-Za-z_]\w*\)[sdrf]",
    re.IGNORECASE,
)


def technical_words(text: Any) -> list[str]:
    """What in *text* does not belong in a sentence a person reads, by kind,
    each kind once.  ``[]`` for plain words or for anything not text."""
    if not isinstance(text, str) or not text.strip():
        return []
    judged = _NAMES.sub(" ", _QUOTED.sub(" ", text))
    return [name for name, pattern in _PATTERNS if pattern.search(judged)]


#: The kind a marked code name answers; every other kind is wording.
CODE_NAME = "a code name"
#: Python's printed form of a collection.  The source check refuses a new one
#: (``scripts/audit_plain_words.py``); a failure already raised with one keeps
#: its own words, because the same brackets are how a sentence shows the
#: shape of an input (``{"driver": true}``), and Kiln's everyday words for a
#: failure say less than that.
PRINTED_LIST = "a printed list"
#: Python's own failures whose text is never a sentence, whatever words it
#: holds (a missing key's text is the key).  Matched by exact type: a failure
#: Kiln defines on top of one of these speaks for itself.
_NEVER_A_SENTENCE = frozenset({
    KeyError, IndexError, AttributeError, AssertionError, NameError, ZeroDivisionError,
    UnicodeDecodeError, UnicodeEncodeError, ModuleNotFoundError, RecursionError,
})
_NEVER_A_SENTENCE_NAMES = frozenset({"JSONDecodeError", "CalledProcessError", "BadZipFile"})
#: Packages whose own failures are written for a person to read.
_KILN_PACKAGES = ("kiln", "kiln_pro")


def _own_words(exc: BaseException) -> str:
    """The text *exc* carries: a lookup failure's own message, not Python's
    quoted copy of it."""
    if isinstance(exc, KeyError) and len(exc.args) == 1 and isinstance(exc.args[0], str):
        return exc.args[0].strip()
    return str(exc).strip()


def _a_written_lookup_message(exc: BaseException) -> bool:
    """Whether a lookup failure carries a sentence someone wrote ("No session
    for printer 'x'"), not only the key that was missing."""
    return isinstance(exc, KeyError) and _own_words(exc).count(" ") >= 2


def _is_plain(exc: BaseException) -> bool:
    """Whether *exc*'s own text may be shown as it is: a failure Kiln raises
    under its own name was written to be read; anything else is judged by
    its words."""
    text = _own_words(exc)
    if not text:
        return False
    if (type(exc).__module__ or "").split(".")[0] in _KILN_PACKAGES:
        return True
    never = type(exc) in _NEVER_A_SENTENCE or type(exc).__name__ in _NEVER_A_SENTENCE_NAMES
    if never and not _a_written_lookup_message(exc):
        return False
    return not [kind for kind in technical_words(text) if kind not in (CODE_NAME, PRINTED_LIST)]


def listed(items: Any, *, last: str = "or", quoted: bool = True) -> str:
    """*items* said in a sentence: ``"`a`, `b` or `c`"``.

    For any list, set, tuple, dict (its keys) or other iterable of values a
    person may type back, each in backticks.  *last* joins the final pair
    ("or" for a choice, "and" for a set of things).  An enum member is said
    by its value; a tuple of values (a pair of settings) as ``a + b``.
    ``"none"`` when there is nothing to say.
    """
    if isinstance(items, str):
        items = [items]
    words: list[str] = []
    for item in items or ():
        item = getattr(item, "value", item)
        if isinstance(item, tuple):
            item = " + ".join(str(getattr(part, "value", part)) for part in item)
        text = str(item)
        words.append(f"`{text}`" if quoted else text)
    if not words:
        return "none"
    if len(words) == 1:
        return words[0]
    return f"{', '.join(words[:-1])} {last} {words[-1]}"


def said(exc: BaseException | None) -> str:
    """What *exc* says, for a sentence a person reads: its own words when
    they are plain (Kiln's own refusals are), else the failure in everyday
    words (:func:`kiln.failure_kind.in_words`)."""
    from kiln.failure_kind import in_words

    if exc is None:
        return in_words(None)
    return _own_words(exc) if _is_plain(exc) else in_words(exc)


def sentence(exc: BaseException | None) -> str:
    """:func:`said` for a reply field that holds nothing else: a failure's
    own plain words exactly as written, or Kiln's everyday words for it as a
    sentence (a capital letter and a full stop).  Inside a longer sentence,
    use :func:`said`."""
    if exc is not None and _is_plain(exc):
        return _own_words(exc)
    from kiln.failure_kind import in_words

    words = in_words(exc)
    return words[:1].upper() + words[1:] + ("" if words.endswith((".", "!", "?")) else ".")


def detail_of(exc: BaseException | None) -> str:
    """The technical text of *exc* for a reply's ``detail``: its type and its
    own words, with secrets and home folders taken out."""
    if exc is None:
        return ""
    from kiln.redaction import redact_for_report

    raw = str(exc).strip()
    return redact_for_report(f"{type(exc).__name__}: {raw}" if raw else type(exc).__name__)


def detail_field(exc: BaseException | None) -> dict[str, str]:
    """``{"detail": ...}`` for a reply whose sentence :func:`said` reworded,
    else ``{}``: a failure that already speaks plainly adds nothing, so a
    reply keeps its shape.  Spread it into the reply (``**detail_field(exc)``)."""
    if exc is None or _is_plain(exc):
        return {}
    return {DETAIL_FIELD: detail_of(exc)}


_DOUBLED_STOP = re.compile(r"(?<![.])\.\.(?![.])")


def one_full_stop(text: str) -> str:
    """*text* with a doubled full stop made one: a door that ends its own
    sentence after a failure's words, which end in one already, wrote two.
    An ellipsis stays."""
    return _DOUBLED_STOP.sub(".", text) if isinstance(text, str) else text


def reworded(message: str, exc: BaseException | None) -> tuple[str, str | None]:
    """``(message, detail)``: *message* as a person reads it, built while
    *exc* was being handled.  Where the message carries the exception's own
    technical text, that text becomes everyday words and is returned as the
    detail (secrets and home folders taken out) for an agent or a developer.
    A sentence the door wrote is never changed, past a doubled full stop
    made one (:func:`one_full_stop`).  ``detail`` is ``None`` when nothing
    was reworded."""
    if not isinstance(message, str):
        return message, None
    detail: str | None = None
    raw = str(exc).strip() if exc is not None else ""
    if exc is not None and not _is_plain(exc):
        from kiln.failure_kind import in_words

        words = in_words(exc)
        named = f"{type(exc).__name__}: {raw}" if raw else type(exc).__name__
        for technical in (named, raw, type(exc).__name__):
            if technical and technical in message:
                whole = message.strip() == technical
                message = message.replace(technical, words[:1].upper() + words[1:] + "." if whole else words)
                detail = detail_of(exc)
                break
    if detail is None and exc is not None:
        # What a program Kiln ran printed, kept out of the sentence by the
        # failure itself (kiln.slicer.slicer_stopped).
        program = getattr(exc, "program_said", None)
        if isinstance(program, str) and program.strip():
            from kiln.redaction import redact_for_report

            detail = redact_for_report(program.strip())
    return one_full_stop(message), detail


__all__ = [
    "CODE_NAME", "DETAIL_FIELD", "PERSON_FIELDS", "detail_field", "detail_of",
    "listed", "one_full_stop", "reworded", "said", "sentence", "technical_words",
]
