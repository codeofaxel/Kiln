"""Public tools a signed-in install runs on Kiln's servers.

Some of public Kiln's design and analysis tools give a fuller answer on
Kiln's servers than on this computer alone: there they run with Kiln's own
checks beside them, the same way they run for Kiln's hosted connector.  The
bundled manifest names those tools (the ``served_public`` block of
``pro_tool_manifest.json``, written by kiln-pro, https://kiln3d.com), what
each needs sent, and which calls stay on this computer: a call naming a value
kept here, or one whose OpenSCAD reads a file here (:mod:`kiln.scad_reads`),
since Kiln's servers cannot open it.  Nothing here keeps a list of its own.

On an install without kiln-pro, signed in, a call to a named tool is three
steps: the files it names are sent (:func:`kiln.served_makes.send_inputs`),
the same tool runs on Kiln's servers (:func:`kiln.server._pro_api_call`),
and the files it wrote come back, saved where the call asked for them or
under ``~/.kiln/served/files``, with their paths on this computer in the
answer.  The answer is otherwise the servers' own, word for word.  A tool
that answers for one of this computer's printers (the manifest names it
``reads_first``) first reads what its printers ARE -- name, model, the
nozzle size the printer reports, unless the call states one -- and sends
that with the call, never an address or a credential
(:func:`kiln.served_steps.read_first`).

Signed out, offline, or turned away, the tool runs on this computer
instead, and the first such answer for each of the four causes
(:mod:`kiln.served_answer`) says why, once per session.  With kiln-pro in
the process (Kiln's servers themselves) every tool runs here.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import re
import sys
import threading
from pathlib import Path
from typing import Any

from kiln.api_device import client_headers
from kiln.served_answer import read_refusal

logger = logging.getLogger(__name__)

#: The version of the manifest block this build reads.
SCHEMA_VERSION = 1

#: Where the note rides on an answer made here instead.
NOTE_KEY = "answered_on_this_computer"

#: A 200 that is the servers' door, not the tool, saying no: a file the call
#: sent was gone by the time the tool ran.  Worth one more try, never the
#: tool's own answer.
_FILE_GONE_CODE = "SOURCE_NOT_AVAILABLE"

_TOKEN_SHAPE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
_FETCH_TIMEOUT_S = 300.0

_tools: dict[str, dict[str, Any]] = {}
_said: set[str] = set()
_lock = threading.Lock()

#: Why the servers' answer did not come, held while the same call runs on
#: this computer instead (:func:`here_after`), so a tool with nothing of its
#: own to answer with can say that cause instead of guessing one.
_NOT_ASKED = object()
_missed: contextvars.ContextVar[Any] = contextvars.ContextVar("kiln_served_public_missed", default=_NOT_ASKED)


def load(block: Any) -> None:
    """Take the manifest's ``served_public`` block.  A block of a version
    this build cannot read leaves every tool on this computer."""
    with _lock:
        _tools.clear()
        if not isinstance(block, dict) or block.get("schema_version") != SCHEMA_VERSION:
            return
        tools = block.get("tools")
        if not isinstance(tools, dict):
            return
        for name, entry in tools.items():
            if isinstance(name, str) and isinstance(entry, dict):
                _tools[name] = entry


def _kiln_pro_here() -> bool:
    """Whether kiln-pro is loaded in this process, so the tool's whole
    answer is made here (Kiln's servers run every tool this way).  The same
    fact that decided, at start, whether the paid-tool stubs were needed."""
    return sys.modules.get("kiln_pro") is not None


def plan(name: str, arguments: dict[str, Any] | None) -> dict[str, Any] | None:
    """The manifest entry when this call is run on Kiln's servers, else
    ``None``: the tool is not named, kiln-pro is here, or the call's own
    arguments reach something kept on this computer -- a value the entry
    names (``stays_here_when``), or source that reads a file here
    (``stays_here_when_source_reads``, :func:`_source_reads_here`)."""
    entry = _tools.get(name)
    if entry is None or _kiln_pro_here() or entry.get("asked_by_the_tool"):
        # ``asked_by_the_tool``: the tool runs here and asks the servers
        # itself, for the calls that need them (:func:`answer_or_missed`).
        return None
    for param, values in (entry.get("stays_here_when") or {}).items():
        if isinstance(values, list) and (arguments or {}).get(param) in values:
            return None
    if _source_reads_here(entry, arguments or {}):
        return None
    return entry


#: Kinds of source a manifest entry's ``stays_here_when_source_reads`` names:
#: OpenSCAD written in the argument, or a ``.scad`` file the argument names.
_OPENSCAD_TEXT = "openscad"
_OPENSCAD_FILE = "openscad_file"


def _source_reads_here(entry: dict[str, Any], arguments: dict[str, Any]) -> bool:
    """Whether the source this call builds reads a file other than Kiln's
    bundled OpenSCAD libraries (:func:`kiln.scad_reads.reads_beyond_bundled_libraries`).
    Such a file is on this computer, so the build is too.

    The entry's ``stays_here_when_source_reads`` maps each argument that
    carries source to its kind.  A file is skipped when the call also gives
    the source as text (the text is what is built,
    :func:`kiln.served_makes.send_inputs`), and when it cannot be read whole
    here: sending it is refused here too, and the tool says why.  A kind
    this build cannot read keeps any call that sets it here."""
    sources = entry.get("stays_here_when_source_reads")
    if not isinstance(sources, dict) or not sources:
        return False
    from kiln import scad_reads

    as_text = (entry.get("inputs") or {}).get("text") or {}
    for param, kind in sources.items():
        value = arguments.get(param)
        if not isinstance(value, str) or not value.strip():
            continue
        if kind == _OPENSCAD_TEXT:
            source = value
        elif kind == _OPENSCAD_FILE:
            twin = as_text.get(param) if isinstance(as_text, dict) else None
            given = arguments.get(twin) if isinstance(twin, str) else None
            if isinstance(given, str) and given.strip():
                continue
            source = _file_text(value)
            if source is None:
                continue
        else:
            return True
        if scad_reads.reads_beyond_bundled_libraries(source):
            return True
    return False


def _file_text(value: str) -> str | None:
    """The text of the file *value* names, read the way it would be sent
    (:func:`kiln.served_makes.send_inputs`), or ``None`` when it cannot be."""
    from kiln import served_makes

    try:
        local = Path(value.strip()).expanduser()
        if not local.is_file() or local.stat().st_size > served_makes.MAX_UPLOAD_BYTES:
            return None
        return local.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError, RuntimeError):
        return None


def ask(
    name: str, arguments: dict[str, Any], entry: dict[str, Any], *, timeout_s: float | None = None,
) -> tuple[dict[str, Any] | None, Any]:
    """Run *name* on Kiln's servers.  ``(answer, None)`` with every file it
    wrote saved here (or, for a picture whose hidden details could not be
    removed, the refusal that says so: nothing was sent and nothing runs
    here), or ``(None, miss)`` when it should run here instead:
    *miss* is the :class:`kiln.served_answer.Miss` to say, or ``None`` when
    there is nothing to say (the tool, run here, names a missing file
    itself).  *timeout_s* bounds the wait for the answer (default: the wait
    a make gets).  Blocking; never raises."""
    import kiln.server as srv
    from kiln import served_makes
    from kiln.photo_privacy import NOT_CLEANED_CODE
    from kiln.served_answer import SESSION_EXPIRED_CODE, Miss, classify_answer

    try:
        bearer, expired = srv._served_bearer()
        if not bearer:
            code = SESSION_EXPIRED_CODE if expired is not None else "KILN_ACCOUNT_NOT_PAIRED"
            return None, Miss("signed_out", code)
        facts, not_read = _read_first(name, arguments, entry)
        if not_read is not None:
            return None, classify_answer(not_read) or Miss("refused")
        trip: dict[str, Any] = {}
        kwargs, refusal = served_makes.send_inputs(
            name, dict(arguments), entry.get("inputs"), trip,
        )
        if refusal is not None:
            if refusal.get("code") == "FILE_NOT_FOUND":
                return None, None
            if refusal.get("code") == NOT_CLEANED_CODE:
                # A picture whose hidden details could not be removed was not
                # sent: that refusal is the answer, never a reason to run here.
                return refusal, None
            return None, classify_answer(refusal) or Miss("unanswered")
        if facts:
            kwargs["step_results"] = facts
        http: dict[str, Any] = {}
        answer = srv._pro_api_call(
            name, _timeout=timeout_s or srv._SERVED_MAKE_WAIT_S, _http=http, **kwargs,
        )
        if http.get("status") != 200:
            return None, classify_answer(answer) or Miss("unanswered", "KILN_API_HTTP_ERROR")
        if isinstance(answer, dict) and answer.get("code") == _FILE_GONE_CODE:
            return None, Miss("unanswered", _FILE_GONE_CODE, read_refusal(answer).said)
        answer, whole = _bring_home(answer, trip)
        show_the_file_sent(answer, arguments, entry)
        if trip.get("packed_from") and isinstance(answer, dict) and answer.get("success") is True:
            # A file that travelled packed is told about as the one given.
            answer = served_makes._told_about_the_file_given(answer, trip["packed_from"][0])
        if not whole:
            # The servers made a file this computer did not receive: an
            # answer pointing at it would open nothing.
            return None, Miss("unanswered", "FILE_NOT_BROUGHT")
        return answer, None
    except Exception as exc:  # noqa: BLE001 -- the tool still runs here
        logger.debug("served public: %s not run on Kiln's servers", name, exc_info=True)
        return None, Miss("unanswered", "SERVER_UNREACHABLE", str(exc)[:400])


#: The key an answer names the file to show on the 3D stage by.
_STAGE_KEY = "stage_mesh_path"


def show_the_file_sent(answer: Any, arguments: dict[str, Any], entry: dict[str, Any]) -> None:
    """Point a served answer's stage at the file on this computer, in place.

    Kiln's servers name a file the call sent by its name alone.  When the
    answer asks the stage to show that file, the stage needs the one here:
    the file this call sent under that name.  A name no sent file carries
    is not shown.  A file already on this computer is left alone."""
    if not isinstance(answer, dict):
        return
    shown = answer.get(_STAGE_KEY)
    if not isinstance(shown, str) or not shown:
        return
    if Path(shown).is_absolute() and Path(shown).is_file():
        return
    inputs = entry.get("inputs") or {}
    params = [inputs.get("mesh"), *(inputs.get("files") or {})]
    sent = {
        str(Path(value).expanduser().absolute())
        for value in (arguments.get(p) for p in params if isinstance(p, str))
        if isinstance(value, str) and Path(value).is_file() and Path(value).name == Path(shown).name
    }
    if len(sent) == 1:
        answer[_STAGE_KEY] = sent.pop()
    else:
        answer.pop(_STAGE_KEY, None)


def _read_first(
    name: str, arguments: dict[str, Any], entry: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """What this computer reads for the call before it goes (the manifest
    entry's ``reads_first``: which printer the call is about, its model,
    the nozzle it reports), as ``step_results``; ``({}, None)`` when the
    entry asks for nothing, ``({}, refusal)`` when a reading is refused."""
    reads = entry.get("reads_first")
    if not reads:
        return {}, None
    from kiln import served_steps

    param = entry.get("printer_param")
    asked = arguments.get(param) if isinstance(param, str) else None
    if any(_a_size(arguments.get(p)) for p in entry.get("nozzle_params") or [] if isinstance(p, str)):
        # The call states its nozzle; the printer's own setting would lose.
        reads = [
            dict(read, want=[w for w in read.get("want") or [] if w != "nozzle"])
            if isinstance(read, dict) else read
            for read in reads
        ]
    facts, refusal = served_steps.read_first(
        name, reads, printer_name=str(asked or ""), call=arguments,
    )
    listed = (facts.get("printer_facts") or {}).get("data") or {}
    if refusal is None and not listed.get("printers"):
        # No printer set up here: nothing to say about one.
        facts.pop("printer_facts", None)
    return facts, refusal


def _a_size(value: Any) -> bool:
    """Whether *value* states a size: a positive number."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


#: What a free account does for a make, said once when a make ran on this
#: computer only because the install was never signed in.
DESIGN_OFFER = (
    "Made on this computer. With a free Kiln account, Kiln makes it on its "
    "servers and you can keep it in your Kiln account, which keeps the full "
    "history of the designs you save to it (branch, undo a change, compare "
    "versions), and open it on kiln3d.com from any computer."
)


def _design_offer(name: str, result: dict[str, Any], miss: Any) -> bool:
    """A make that ran here because the install was never signed in carries
    the one-time account offer, and otherwise nothing about why: the make is
    whole, and "sign in" every session would be the nag the offer's pacing
    exists to prevent.  True when this answer is settled here."""
    from kiln.served_answer import kind_of_tool
    from kiln.signin_offer import FIELD, offer

    if miss.cause != "signed_out" or miss.code != "KILN_ACCOUNT_NOT_PAIRED":
        return False
    if kind_of_tool(name) != "made":
        return False
    if result.get("success") is not False:
        block = offer("design", DESIGN_OFFER)
        if block is not None:
            result[FIELD] = block
    return True


@contextlib.contextmanager
def here_after(miss: Any):
    """Run the block as the call the servers just missed, for *miss*'s cause."""
    token = _missed.set(miss)
    try:
        yield
    finally:
        _missed.reset(token)


def answer_or_missed(name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any] | None, Any]:
    """For a public tool whose answer only Kiln's servers can give: the
    servers' answer, or the :class:`kiln.served_answer.Miss` saying why not.

    Inside a call the dispatcher already sent (:func:`here_after`) the
    servers are not asked twice: the miss it got is the answer.  Called any
    other way, the servers are asked here.  Blocking; never raises.
    """
    from kiln.served_answer import Miss

    held = _missed.get()
    if held is not _NOT_ASKED:
        return None, held or Miss("unanswered")
    answer, miss = ask(name, dict(arguments), _tools.get(name) or {})
    if answer is not None:
        return answer, None
    return None, miss or Miss("unanswered")


def missed_here() -> Any:
    """The :class:`kiln.served_answer.Miss` this call is running for, when
    it is the one Kiln's servers did not answer (:func:`here_after`), else
    ``None``.  Asks nothing."""
    held = _missed.get()
    if held is _NOT_ASKED:
        return None
    from kiln.served_answer import Miss

    return held or Miss("unanswered")


def why_made_here(on_the_line: str, *, cannot: str, wont: str, not_asked: str) -> tuple[str, dict[str, Any]]:
    """``(note, miss fields)`` for an answer made on this computer that
    lacks what Kiln's servers add to it: the sentence for the miss this call
    is running for (:func:`missed_here`), in :func:`kiln.served_answer.sentence`'s
    parts, with ``why`` / ``why_code`` / ``why_detail`` to set beside it.
    When no served ask was made for this call (the tool's engine called
    directly), *not_asked* and no fields: there is no cause to name.  With
    kiln-pro in the process (Kiln's servers) the answer is made whole here,
    so ``("", {})``."""
    from kiln.served_answer import fields, sentence

    if _kiln_pro_here():
        return "", {}
    miss = missed_here()
    if miss is None:
        return not_asked, {}
    note = sentence(
        miss, feature="servers", on_the_line=on_the_line, cannot=cannot, wont=wont, then="ask again",
    )
    return note, fields(miss)


def already_missed() -> bool:
    """Whether this call is one Kiln's servers were already asked for and did
    not answer (it is running inside :func:`here_after`), so nothing inside
    it asks them again."""
    return _missed.get() is not _NOT_ASKED


def first_this_session(what: str) -> bool:
    """True the first time *what* comes up in this session, False after.

    The one pacing every "said once per session" note uses: a cause a tool
    answered on this computer for (:func:`say_once`), or a key of a door's
    own."""
    with _lock:
        if what in _said:
            return False
        _said.add(what)
        return True


def say_once(name: str, result: Any, miss: Any) -> Any:
    """*result*, made on this computer, with the first note this session
    for *miss*'s cause.  Later answers for the same cause say nothing.

    A make on an install that was never signed in carries the account offer
    instead (:mod:`kiln.signin_offer`, once per install), because what the
    person missed there is what a free account would have kept for them."""
    if miss is None or not isinstance(result, dict):
        return result
    from kiln.served_answer import CAUSES, fields, sentence

    if result.get("why") in CAUSES:
        # Already a worded miss: nothing was answered here to note.
        return result

    if _design_offer(name, result, miss):
        return result
    if not first_this_session(miss.cause):
        return result
    result[NOTE_KEY] = {
        "note": sentence(
            miss,
            feature="servers",
            on_the_line="This answer comes from this computer alone, without what Kiln's servers add to it",
            cannot=f"run {name} on its servers",
            wont="answered here instead",
            then="ask again",
        ),
        **fields(miss),
    }
    return result


# ---------------------------------------------------------------------------
# The files an answer names, brought to this computer
# ---------------------------------------------------------------------------


def _bring_home(answer: Any, trip: dict[str, Any]) -> tuple[Any, bool]:
    """``(answer, whole)``: *answer* with every file the servers handed over
    saved here and named by its path here, and whether every one arrived.
    A failed answer carries no files and is whole as it is."""
    from kiln import served_makes

    if not isinstance(answer, dict) or answer.get("success") is False or answer.get("status") == "error":
        return answer, True
    hand_over = answer.get("hand_over")
    if isinstance(hand_over, dict) and hand_over.get("available") is False:
        return answer, False
    before = _handed_over_paths(answer)
    served_makes._bring_documents(answer)
    served_makes._bring_files(answer, trip)
    moved = {
        theirs: item["path"]
        for (block, index), theirs in before.items()
        if isinstance(item := answer[block][index], dict)
        and item.get("on_this_computer") and isinstance(item.get("path"), str)
    }
    whole = all(
        item.get("on_this_computer") is not False
        for block in ("documents", "files")
        for item in (answer.get(block) or [])
        if isinstance(item, dict)
    )
    for key in ("artifact", "step_artifact"):
        whole = _bring_model(answer, answer, key, trip, moved) and whole
    if isinstance(answer.get("step"), dict):
        whole = _bring_model(answer, answer["step"], "artifact", trip, moved) and whole
    # A path the answer also quotes in its words ("Compiled to /tmp/...")
    # reads as the file here too.
    _replace_inside(answer, moved)
    served_makes._scrub_below_the_top(answer)
    return served_makes._without_server_files(answer), whole


def _handed_over_paths(answer: dict[str, Any]) -> dict[tuple[str, int], str]:
    """``{(block, index): servers' path}`` for each handed-over document or
    file whose place in the answer is named, read before it is saved."""
    from kiln import served_makes

    found: dict[tuple[str, int], str] = {}
    for block in ("documents", "files"):
        for index, item in enumerate(answer.get(block) or []):
            slot = served_makes._slot(answer, item.get("at")) if isinstance(item, dict) else None
            if slot is not None and isinstance(slot[0][slot[1]], str):
                found[(block, index)] = slot[0][slot[1]]
    return found


def _replace_inside(value: Any, moved: dict[str, str], depth: int = 0) -> Any:
    """Every string in *value* with each servers' path in *moved* replaced,
    wherever it appears in the string, by the path here."""
    if not moved or depth > 8:
        return value
    if isinstance(value, str):
        for theirs, ours in moved.items():
            if theirs and theirs in value:
                value = value.replace(theirs, ours)
        return value
    if isinstance(value, dict):
        for key, item in value.items():
            value[key] = _replace_inside(item, moved, depth + 1)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            value[index] = _replace_inside(item, moved, depth + 1)
    return value


def _bring_model(
    answer: dict[str, Any], holder: dict[str, Any], key: str, trip: dict[str, Any],
    moved: dict[str, str],
) -> bool:
    """Save the model a handed-over token names (``holder[key]``) where the
    answer says it sits (its ``at``), note the move in *moved*, and drop the
    token block.  ``False`` when there was a model to save and it did not
    arrive.  A make that must be kept first (a metered make) is not one this
    module is handed."""
    from kiln import served_makes

    block = holder.get(key)
    if not isinstance(block, dict):
        return True
    keep = block.get("keep")
    if isinstance(keep, dict) and keep.get("required"):
        return True
    holder.pop(key, None)
    token = str(block.get("artifact_token") or "")
    kind = str(block.get("format") or "stl").lower()
    slot = served_makes._slot(answer, block.get("at"))
    suffix = served_makes._KIND_SUFFIX.get(kind)
    if not _TOKEN_SHAPE.match(token) or slot is None or suffix is None:
        return False
    container, at_key = slot
    theirs = container[at_key]
    if not isinstance(theirs, str) or not served_makes._is_elsewhere(theirs):
        return True  # already saved here by another hand-over
    data = _fetch(token)
    if data is None:
        return False
    path = _destination(block.get("at"), theirs, token, suffix, trip)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    except OSError:
        logger.debug("served public: %s not saved", path, exc_info=True)
        return False
    served_makes.lay_notes_beside(token, path)
    container[at_key] = str(path)
    moved[theirs] = str(path)
    files = answer.get("files")
    if not isinstance(files, list):
        files = answer["files"] = []
    files.append({
        "filename": path.name,
        "format": kind,
        "path": str(path),
        "on_this_computer": True,
    })
    return True


def _destination(at: Any, theirs: str, token: str, suffix: str, trip: dict[str, Any]) -> Path:
    """Where a handed-over model is saved: the path the call asked for it
    (its parameter), else the folder the call named, else
    ``~/.kiln/served/files``."""
    from kiln import served_makes

    wanted = (trip or {}).get("output_files") or {}
    if isinstance(at, list) and len(at) == 1 and isinstance(wanted.get(at[0]), str):
        return Path(wanted[at[0]]).expanduser()
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(theirs).stem).strip("-.") or "model"
    folder = next(iter(((trip or {}).get("output_folders") or {}).values()), None)
    if folder:
        return Path(folder).expanduser() / f"{stem[:80]}{suffix}"
    return served_makes.files_dir() / f"{stem[:80]}-{token[:6]}{suffix}"


def _fetch(token: str) -> bytes | None:
    """The bytes the servers hold under *token*, or ``None``."""
    import httpx

    from kiln import served_makes

    bearer = served_makes._bearer()
    if not bearer:
        return None
    try:
        resp = httpx.get(
            f"{served_makes._api_base()}/api/artifact/{token}",
            headers=client_headers({"Authorization": f"Bearer {bearer}"}),
            timeout=_FETCH_TIMEOUT_S,
        )
    except Exception:  # noqa: BLE001 -- the answer stands without the file
        logger.debug("served public: file not fetched", exc_info=True)
        return None
    if resp.status_code != 200 or "json" in (resp.headers.get("content-type") or "").lower():
        return None
    data = resp.content
    if not data or len(data) > served_makes.MAX_FILE_BYTES:
        return None
    return data


def _reset_for_tests() -> None:
    with _lock:
        _tools.clear()
        _said.clear()
    from kiln import make_words

    make_words._reset_for_tests()


__all__ = [
    "NOTE_KEY", "SCHEMA_VERSION", "already_missed", "ask", "first_this_session", "load", "plan", "say_once",
    "why_made_here",
]
