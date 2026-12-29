"""Pictures a reply carries for the person, shown in the chat itself.

A tool that has a picture for the person -- a printer maker's photo of a repair
step, say -- puts it in its reply under :data:`PICTURES_KEY` with
:func:`picture`: the picture's address, one line on what it shows, and whose it
is.  That is the whole contract for a tool.  The rest happens here, the same way
for every tool:

* **The picture rides the answer.**  When the answer leaves a Kiln server a
  person runs on their own computer, each picture is fetched from its owner's
  site and added to the answer as an image, with its credit line beside it, so
  a chat app shows it and the model can see what it is telling the person.  The
  picture is held in memory for the length of the call: never written to disk,
  never kept, never fetched by Kiln's servers.
* **A window, where the chat app draws Kiln's windows.**  Tools on
  :data:`PICTURE_TOOLS` open :data:`PICTURES_RESOURCE_URI`, a small window that
  shows the reply's pictures inline, each under its credit and with its link.
  The window asks for each picture through ``kiln_picture``, its own verb, by a
  token this module handed out; the verb fetches the picture the same way and
  hands it to the window alone.
* **The address stays in the reply**, so a picture that could not be fetched is
  still one click away, and a chat app that shows neither still has the link.
* **Marks, where a picture carries them.**  A picture may come with marks
  (:mod:`kiln.picture_marks`): lettered boxes and a line of words for each.
  They are drawn here, on the picture this computer fetched, and only when
  that picture is the exact one the marks were placed on; otherwise the
  picture is shown as it is and its entry says ``marks_drawn: false``.

Only the tools on :data:`PICTURE_TOOLS` get their pictures fetched: a reply
from any other tool may carry words someone else wrote, and those never make
this computer fetch anything.  A picture is fetched only over ``https``, from a
host whose every address is public, connecting to the address that was checked,
through at most :data:`MAX_REDIRECTS` redirects each checked the same way, as one
of the common picture types and under :data:`MAX_PICTURE_BYTES`; anything else
stays a link.  Set ``KILN_NO_INLINE_PICTURES=1`` to leave every picture a link.
"""

from __future__ import annotations

import base64
import contextlib
import ipaddress
import json
import logging
import os
import secrets
import socket
import threading
import time
import urllib.parse
from collections import OrderedDict
from typing import Any

logger = logging.getLogger(__name__)

#: The reply key a tool puts its pictures under.  One meaning: pictures FOR
#: THE PERSON, each in the :func:`picture` shape.
PICTURES_KEY = "pictures_to_show"

#: Leave every picture a link (an air-gapped install, a slow line).
OPT_OUT_ENV = "KILN_NO_INLINE_PICTURES"

#: The window tools on :data:`PICTURE_TOOLS` open.
PICTURES_RESOURCE_URI = "ui://kiln/pictures"
PICTURES_RESOURCE_NAME = "kiln_pictures"
#: The window's own verb.
PICTURE_VERB = "kiln_picture"
#: The MCP Apps mime type (exact string the spec names).
MCP_APP_MIME_TYPE = "text/html;profile=mcp-app"
#: The window loads nothing beyond itself: every picture reaches it through
#: its verb, as data.  Written out even though it is empty, so the window
#: declares its policy instead of leaving it unsaid.
PANEL_CSP: dict[str, list[str]] = {"connectDomains": [], "resourceDomains": []}

#: Tools whose replies carry pictures for the person: their declaration opens
#: the window, and only their answers get pictures fetched.  A tool that starts
#: carrying :data:`PICTURES_KEY` joins this list.
PICTURE_TOOLS: frozenset[str] = frozenset({"repair_guide"})

#: The most pictures one answer carries as images.  The rest stay links.
#: When a reply has more, the ones with marks go first, in the reply's order.
MAX_PICTURES_PER_ANSWER = 4
#: The most a picture may weigh to ride an answer.
MAX_PICTURE_BYTES = 3_000_000
#: How long one picture may take to arrive, start to finish: every redirect,
#: the handshake and the last byte.  A site that keeps sending a byte at a time
#: is cut off here too.
FETCH_TIMEOUT_S = 6.0
#: The longest the lookup of a maker's address is waited for, inside that.
LOOKUP_TIMEOUT_S = 3.0
#: The most redirects one picture may take.
MAX_REDIRECTS = 3
#: The answers a site gives when it will not serve this client.
_REFUSALS = (401, 402, 403, 429, 451)
#: What :func:`fetch` returns, in place of a picture, when the site refused it.
REFUSED: tuple[()] = ()

#: The picture types an answer carries, by their first bytes.
_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)

#: Tokens the window may redeem, newest last, bounded.
_TOKENS_MAX = 256
_tokens: OrderedDict[str, dict[str, Any]] = OrderedDict()


#: Names that only mean something on the person's own network.
_LOCAL_NAMES = ("local", "localhost", "localdomain", "lan", "home", "internal", "intranet", "corp", "home.arpa")


class _NotPublic(ValueError):
    """An address Kiln neither asks for nor hands to a person."""


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    return ip.is_global and not ip.is_multicast


def public_link(url: Any) -> str | None:
    """*url* when it reads as an ``https`` address on the public internet, else ``None``.

    What every address in a reply has to pass, read from its text alone; the
    request itself also checks where the name leads (:func:`_public_address`).
    """
    if not isinstance(url, str) or not url or url != url.strip() or "\\" in url or any(ord(c) < 32 for c in url):
        return None
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "https" or not parts.hostname or "@" in parts.netloc:
            return None
        _ = parts.port  # raises on a port that is not one
        host = parts.hostname.encode("idna").decode("ascii").rstrip(".").lower()
        try:
            return url if _is_public(host) else None
        except ValueError:
            pass  # a name, not a number
        last = host.rsplit(".", 1)[-1]
        if "." not in host or last[:1].isdigit() or host.endswith(tuple("." + name for name in _LOCAL_NAMES)):
            return None
        return url
    except ValueError:  # an address nothing could open
        return None


#: Said under a picture whose marks could not be used.
MARKS_LEFT_OUT = "Kiln could not draw its marks on this picture, so it is shown without them."


def _client_name() -> str:
    """The name Kiln gives a site it asks for a picture: its own."""
    from kiln.version_check import PACKAGE_NAME, _current_version

    return f"{PACKAGE_NAME}/{_current_version()}"


def refused_line(whose: str, page_url: Any, *, count: int = 1) -> str:
    """What the person is told, and given, in place of a picture its site
    did not let Kiln fetch.  *whose* reads as an owner: "Prusa's"."""
    what, them = ("this picture", "it") if count == 1 else (f"{count} of these pictures", "them")
    page = public_link(page_url)
    where = f"open {them} on their page: {page}" if page else f"look for {them} on their own pages."
    return f"{whose} site did not let Kiln fetch {what}; {where}"


def enabled() -> bool:
    """Whether pictures ride answers on this install."""
    return os.environ.get(OPT_OUT_ENV, "").strip().lower() not in {"1", "true", "yes", "on"}


def picture(
    url: str, *, alt: str, credit: str, page_url: str | None = None, note: str | None = None,
    marks: Any = None, marks_fingerprint: str | None = None,
) -> dict[str, Any] | None:
    """One picture for the person, in the shape every tool writes, or ``None``
    when its address is not one to hand a person (:func:`public_link`).

    *alt* is one line on what the picture shows, so it can be read aloud;
    *credit* names whose picture it is ("Image: Bambu Lab, <their page>");
    *note* is anything the person should know about this picture (it shows
    a sibling model, say).  *marks* and *marks_fingerprint* are the marks to
    draw on it and the fingerprint of the picture they were placed on
    (:mod:`kiln.picture_marks`); both or neither.
    """
    if public_link(url) is None:
        return None
    entry: dict[str, Any] = {"url": url, "alt": str(alt or ""), "credit": str(credit or "")}
    if public_link(page_url):
        entry["page_url"] = page_url
    if marks:
        from kiln import picture_marks

        if marks_fingerprint and picture_marks.well_formed(marks):
            entry["marks"] = marks
            entry["marks_fingerprint"] = str(marks_fingerprint)
        else:
            note = f"{note} {MARKS_LEFT_OUT}" if note else MARKS_LEFT_OUT
    if note:
        entry["note"] = str(note)
    return entry


def pictures_in(reply: Any) -> list[dict[str, Any]]:
    """The pictures a reply carries whose address can be shown, in its order."""
    if not isinstance(reply, dict):
        return []
    found = reply.get(PICTURES_KEY)
    if not isinstance(found, list):
        return []
    return [p for p in found if isinstance(p, dict) and public_link(p.get("url"))]


def wire_url(url: str) -> str:
    """*url* as the wire wants it: a host in its ASCII form, a path in percent-encoding.

    A maker may name a picture in its own language.
    """
    parts = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((
        parts.scheme, parts.netloc.encode("idna").decode("ascii"),
        urllib.parse.quote(parts.path, safe="/%:@+,;=~"),
        urllib.parse.quote(parts.query, safe="=&%+/:@?,;~"), "",
    ))


def _addresses(host: str, port: int) -> list[str]:
    """Every address *host* resolves to, or none when the lookup fails or is
    slower than :data:`LOOKUP_TIMEOUT_S`: the system's own lookup has no time
    limit a caller can set, so it is waited for from outside."""
    found: list[str] = []

    def ask() -> None:
        with contextlib.suppress(Exception):
            found.extend(info[4][0] for info in socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP))

    asker = threading.Thread(target=ask, name="picture-lookup", daemon=True)
    asker.start()
    asker.join(LOOKUP_TIMEOUT_S)
    return [] if asker.is_alive() else found


def _public_address(url: str) -> str | None:
    """The address to connect to for *url*, or ``None`` when its host could
    not be looked up.  Raises :class:`_NotPublic` unless it is ``https`` to a
    host whose every address is public."""
    if public_link(url) is None:
        raise _NotPublic("not a public https address")
    parts = urllib.parse.urlsplit(url)
    addresses = _addresses(parts.hostname or "", parts.port or 443)
    if not all(_is_public(address) for address in addresses):
        raise _NotPublic("the host is not on the public internet")
    return addresses[0] if addresses else None


def _get(url: str, address: str, deadline: float, method: str = "GET") -> tuple[int, str | None, bytes]:
    """One request for *url* (a ``HEAD`` asks without the picture itself), connected to *address* (the one that was checked),
    the certificate checked against the URL's own host.  ``(status, the
    redirect target or None, up to the cap plus one byte of body)``.

    Raises ``TimeoutError`` past *deadline* (``time.monotonic`` seconds).  A
    socket's own timeout starts again with every byte, so a timer cuts the
    connection at the deadline whatever it is doing."""
    import http.client

    from kiln.web_trust import web_context

    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("the picture did not arrive in time")
    live: list[Any] = []

    def cut() -> None:
        for sock in live:
            with contextlib.suppress(OSError):
                socket.socket.shutdown(sock, socket.SHUT_RDWR)

    parts = urllib.parse.urlsplit(wire_url(url))
    host = parts.hostname or ""
    context = web_context()

    class _Pinned(http.client.HTTPSConnection):
        def connect(self) -> None:
            sock = socket.create_connection((address, parts.port or 443), timeout=left)
            self.sock = context.wrap_socket(sock, server_hostname=host, do_handshake_on_connect=False)
            live.append(self.sock)
            self.sock.do_handshake()

    conn = _Pinned(host, parts.port or 443, timeout=left, context=context)
    timer = threading.Timer(left, cut)
    timer.daemon = True
    timer.start()
    try:
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        conn.request(method, path, headers={"User-Agent": _client_name(), "Accept": "image/*"})
        response = conn.getresponse()
        location = response.getheader("Location")
        body = response.read(MAX_PICTURE_BYTES + 1) if 200 <= response.status < 300 else b""
        if time.monotonic() >= deadline:
            # Cut off part-way: what arrived is not the whole picture.
            raise TimeoutError("the picture did not arrive in time")
        promised = response.getheader("Content-Length") or ""
        if body and promised.isdigit() and len(body) < min(int(promised), MAX_PICTURE_BYTES + 1):
            # The far end hung up early, which the read itself does not report.
            raise ConnectionError("the picture arrived cut short")
        return response.status, location, body
    finally:
        timer.cancel()
        conn.close()


def _kind_of(data: bytes) -> str | None:
    for signature, mime in _SIGNATURES:
        if data.startswith(signature):
            return mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _follow(url: str, timeout_s: float, method: str = "GET") -> tuple[int, bytes]:
    """The final ``(status, body)`` for *url*, through at most
    :data:`MAX_REDIRECTS` redirects; every hop is checked by
    :func:`_public_address` and connected to the address it checked."""
    deadline = time.monotonic() + timeout_s
    for _hop in range(MAX_REDIRECTS + 1):
        address = _public_address(url)
        if address is None:
            raise ConnectionError("the site's address could not be looked up")
        status, location, data = _get(url, address, deadline, method)
        if status not in (301, 302, 303, 307, 308) or not location:
            return status, data
        url = urllib.parse.urljoin(url, location)
    raise ConnectionError("too many redirects")


def still_there(url: str, *, timeout_s: float) -> str:
    """Whether the picture at *url* can still be shown, asked without fetching it.

    ``live``; ``gone`` when its site says it is no longer there;
    ``not_showable`` when it is, or leads to, anything but a public ``https``
    address; ``refused`` when its site would not serve Kiln, which is not
    asked again another way; ``unverified`` when Kiln could not tell.  Never
    raises.
    """
    try:
        status, _body = _follow(url, timeout_s, "HEAD")
    except _NotPublic:
        return "not_showable"
    except Exception:  # noqa: BLE001 -- not reaching a site says nothing about the picture
        return "unverified"
    if 200 <= status < 300:
        return "live"
    if status in _REFUSALS:
        return "refused"
    return "gone" if status in (404, 410) else "unverified"


def fetch(url: str) -> tuple[bytes, str] | tuple[()] | None:
    """The picture at *url* as ``(bytes, mime type)``, or ``None``.

    One GET under Kiln's own name, in memory only, by the way :func:`_follow`
    checks.  :data:`REFUSED` when the site will not serve Kiln, or answers
    with a web page in the picture's place; it is not asked another way.
    ``None`` for an address that is not ``https`` to a public host, a
    server that does not answer in time, an answer that is not a picture,
    and a picture larger than :data:`MAX_PICTURE_BYTES`.  Never raises.
    """
    try:
        status, data = _follow(url, FETCH_TIMEOUT_S)
        if status in _REFUSALS or data[:64].lstrip().lower().startswith((b"<!doctype", b"<html")):
            return REFUSED
        if not 200 <= status < 300 or len(data) > MAX_PICTURE_BYTES:
            return None
        mime = _kind_of(data)
        return (data, mime) if mime else None
    except Exception:  # noqa: BLE001 -- a picture that does not arrive stays a link
        logger.debug("picture not fetched: %s", url, exc_info=True)
        return None


def _mint(entry: dict[str, Any]) -> str:
    token = secrets.token_urlsafe(12)
    _tokens[token] = {k: entry[k] for k in ("url", "credit", "marks", "marks_fingerprint") if k in entry}
    while len(_tokens) > _TOKENS_MAX:
        _tokens.popitem(last=False)
    return token


def as_shown(entry: dict[str, Any], data: bytes, mime: str) -> tuple[bytes, str, bool | None]:
    """The picture as the person sees it: ``(bytes, mime type, marks drawn)``.

    ``None`` for *marks drawn* when the entry carries no marks; ``False``
    when it does and they were not drawn, because the fetched picture is
    not the one they were placed on or could not be drawn on.
    """
    marks = entry.get("marks")
    if not marks:
        return data, mime, None
    from kiln import picture_marks

    if picture_marks.matches(data, entry.get("marks_fingerprint")):
        drawn = picture_marks.draw(data, marks, credit=str(entry.get("credit") or ""))
        if drawn:
            return drawn, "image/jpeg", True
    return data, mime, False


def _chosen(shown: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The pictures that ride the answer as images, in the reply's order."""
    if len(shown) <= MAX_PICTURES_PER_ANSWER:
        return shown
    first = [e for e in shown if e.get("marks")] + [e for e in shown if not e.get("marks")]
    keep = {id(e) for e in first[:MAX_PICTURES_PER_ANSWER]}
    return [e for e in shown if id(e) in keep]


def _credit_line(entry: dict[str, Any], n: int, of: int) -> str:
    lead = f"Picture {n} of {of}" if of > 1 else "Picture"
    parts = [f"{lead}: {entry.get('alt') or 'no description'}."]
    if entry.get("note"):
        parts.append(str(entry["note"]))
    if entry.get("credit"):
        parts.append(str(entry["credit"]))
    if entry.get("marks_drawn") is True:
        parts.append("The boxes, letters and words under the picture are Kiln's.")
    elif entry.get("marks_drawn") is False:
        parts.append(
            "Kiln has marks for this picture, but the picture has changed since they were placed, "
            "so it is shown without them."
        )
    return " ".join(parts)


def _image_block(data: bytes, mime: str) -> Any:
    from kiln.mcp_compat import Image

    return Image(data=data, format=mime.split("/", 1)[1]).to_image_content()


def _reply_from_text(result: Any) -> dict[str, Any] | None:
    """The reply a result with no structured content carries as its first text."""
    for block in getattr(result, "content", None) or []:
        text = getattr(block, "text", None)
        if isinstance(text, str):
            try:
                parsed = json.loads(text)
            except ValueError:
                return None
            return parsed if isinstance(parsed, dict) else None
    return None


def _text_block(text: str) -> Any:
    from mcp.types import TextContent

    return TextContent(type="text", text=text)


def attach(result: Any, *, fetcher: Any = None) -> int:
    """Add the pictures a result's reply carries to the result, as images.

    *result* is a tool's ``CallToolResult``; its structured content is the
    reply.  Each picture that arrives goes in as its credit line, then the
    image, after the reply's own text; one its site refused goes in as the
    link to its page instead.  Each picture in the reply also gets a
    ``window_token`` the window redeems.  Returns how many went in.
    Never raises.
    """
    try:
        if not enabled():
            return 0
        from kiln.mcp_compat import result_is_error, result_structured_content, set_result_structured_content

        if result_is_error(result):
            return 0
        reply = result_structured_content(result)
        if not isinstance(reply, dict):
            reply = _reply_from_text(result)
            if reply is None:
                return 0
        shown = pictures_in(reply)
        if shown != reply.get(PICTURES_KEY) and isinstance(reply.get(PICTURES_KEY), list):
            reply[PICTURES_KEY] = shown
            set_result_structured_content(result, reply)
        if not shown:
            return 0
        fetcher = fetcher or fetch
        for entry in shown:
            entry.setdefault("window_token", _mint(entry))
        content = list(getattr(result, "content", None) or [])
        added = 0
        chosen = _chosen(shown)
        from concurrent.futures import ThreadPoolExecutor

        # Fetched side by side: an answer waits for its slowest picture, not their sum.
        with ThreadPoolExecutor(max_workers=len(chosen)) as pool:
            arrived = list(pool.map(lambda e: fetcher(e["url"]), chosen))
        for n, (entry, got) in enumerate(zip(chosen, arrived, strict=True), start=1):
            if got == REFUSED:
                line = refused_line("The maker's", entry.get("page_url"))
                shown = [e for e in shown if e is not entry]
                reply[PICTURES_KEY] = shown
                reply["kiln_note"] = f"{reply['kiln_note']} {line}" if reply.get("kiln_note") else line
                content.append(_text_block(line))
                added += 1
                continue
            if not got:
                continue
            data, mime, drawn = as_shown(entry, *got)
            if drawn is not None:
                entry["marks_drawn"] = drawn
            content.append(_text_block(_credit_line(entry, n, len(chosen))))
            content.append(_image_block(data, mime))
            added += 1
        with contextlib.suppress(Exception):
            set_result_structured_content(result, reply)
        if added:
            result.content = content
        return added
    except Exception:  # noqa: BLE001 -- the answer goes out without its pictures rather than not at all
        logger.debug("pictures not attached", exc_info=True)
        return 0


#: The window: a self-contained page.  It reads the reply's pictures from the
#: tool result the host hands it, asks its verb for each one by token, and
#: shows each under its credit with its link.  A picture that does not come
#: keeps its link and its words.  An answer with no pictures leaves the window
#: empty, see-through and of no height, so the chat shows no blank strip.
PANEL_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Pictures</title>
<style>
  body{margin:0;font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;color:#E6EDF3;background:transparent}
  body.has{background:#0D1117}
  main{display:none}
  body.has main{padding:10px 12px;display:grid;gap:14px}
  figure{margin:0}
  img{display:block;max-width:100%;max-height:520px;border-radius:6px;background:#161B22}
  figcaption{margin-top:6px;color:#C9D1D9}
  .note{color:#F2CC60}
  .credit{color:#8B949E;font-size:12px}
  a{color:#58A6FF}
</style></head>
<body><main id="pictures"></main>
<script>
"use strict";
(function () {
  var nextId = 1, pending = {}, canCall = false, ready = false, last = null;
  function post(m) { try { window.parent.postMessage(m, "*"); } catch (e) {} }
  function request(method, params) {
    var id = nextId++;
    return new Promise(function (resolve, reject) {
      pending[id] = { resolve: resolve, reject: reject };
      post({ jsonrpc: "2.0", id: id, method: method, params: params });
    });
  }
  function notify(method, params) { post({ jsonrpc: "2.0", method: method, params: params || {} }); }
  window.addEventListener("message", function (ev) {
    var m = ev.data;
    if (!m || m.jsonrpc !== "2.0") return;
    if (m.method === undefined && m.id !== undefined) {
      var p = pending[m.id]; if (!p) return; delete pending[m.id];
      if (m.error) p.reject(m.error); else p.resolve(m.result);
      return;
    }
    if (m.method === "ui/notifications/tool-result") show(m.params || {});
    else if ((m.method === "ping" || m.method === "ui/resource-teardown") && m.id !== undefined)
      post({ jsonrpc: "2.0", id: m.id, result: {} });
  });
  request("ui/initialize", {
    appInfo: { name: "kiln-pictures", version: "1.0.0" },
    appCapabilities: { availableDisplayModes: ["inline"] },
    protocolVersion: "2026-01-26"
  }).then(function (r) {
    var caps = (r && r.hostCapabilities) || {};
    canCall = !!caps.serverTools;
    ready = true;
    notify("ui/notifications/initialized");
    if (last) show(last);
  }).catch(function () { ready = true; if (last) show(last); });
  function line(cls, text) {
    var d = document.createElement("div"); d.className = cls; d.textContent = text; return d;
  }
  function show(result) {
    last = result;
    if (!ready) return;
    var sc = result.structuredContent || {};
    var list = sc.pictures_to_show || [];
    var box = document.getElementById("pictures");
    while (box.firstChild) box.removeChild(box.firstChild);
    document.body.className = list.length ? "has" : "";
    list.forEach(function (p) {
      var fig = document.createElement("figure");
      var img = document.createElement("img");
      img.alt = p.alt || "";
      fig.appendChild(img);
      var cap = document.createElement("figcaption");
      cap.appendChild(line("alt", p.alt || ""));
      if (p.note) cap.appendChild(line("note", p.note));
      var credit = line("credit", (p.credit || "") + " ");
      var a = document.createElement("a");
      a.href = p.url; a.target = "_blank"; a.rel = "noopener"; a.textContent = "Open the picture";
      credit.appendChild(a);
      cap.appendChild(credit);
      fig.appendChild(cap);
      box.appendChild(fig);
      img.onerror = function () { img.remove(); };
      if (!canCall || !p.window_token) { img.src = p.url; return; }
      request("tools/call", { name: "kiln_picture", arguments: { window_token: p.window_token } })
        .then(function (r) {
          var got = (r && r.structuredContent) || {};
          if (!got.data_uri && r && r.content && r.content[0] && r.content[0].text) {
            try { got = JSON.parse(r.content[0].text) || {}; } catch (e) { got = {}; }
          }
          if (got.data_uri) img.src = got.data_uri; else img.remove();
        }).catch(function () { img.remove(); });
    });
    setTimeout(function () {
      notify("ui/notifications/size-changed", { width: document.body.offsetWidth, height: list.length ? document.body.offsetHeight : 0 });
    }, 50);
  }
})();
</script></body></html>
"""


def _register_window(mcp: Any) -> bool:
    from kiln.mcp_compat import FunctionResource

    async def _document() -> str:
        return PANEL_HTML

    mcp.add_resource(
        FunctionResource(
            uri=PICTURES_RESOURCE_URI,
            name=PICTURES_RESOURCE_NAME,
            title="Kiln Pictures",
            description="Pictures a Kiln answer carries for you, each under its credit.",
            mime_type=MCP_APP_MIME_TYPE,
            meta={"ui": {"prefersBorder": False, "csp": {k: list(v) for k, v in PANEL_CSP.items()}}},
            fn=_document,
        )
    )
    return True


def _register_verb(mcp: Any) -> bool:
    registry = getattr(getattr(mcp, "_tool_manager", None), "_tools", None)
    if isinstance(registry, dict) and PICTURE_VERB in registry:
        return True

    @mcp.tool(name=PICTURE_VERB, meta={"ui": {"resourceUri": PICTURES_RESOURCE_URI, "visibility": ["app"]}})
    async def kiln_picture(window_token: str) -> dict[str, Any]:
        """Internal support for Kiln's inline pictures window.

        Returns the picture a window token stands for, fetched from its
        owner's site.  Called by the window itself; not useful to call
        directly.
        """
        import asyncio

        held = _tokens.get(str(window_token or ""))
        # A thread, so the server keeps answering while the picture arrives.
        got = await asyncio.to_thread(fetch, held["url"]) if held else None
        if not got:
            return {"success": False, "error": "That picture could not be fetched; its link is under it."}
        data, mime, _drawn = as_shown(held, *got)
        return {"success": True, "data_uri": f"data:{mime};base64," + base64.b64encode(data).decode("ascii")}

    return True


def _stamp(mcp: Any) -> int:
    registry = getattr(getattr(mcp, "_tool_manager", None), "_tools", None)
    if not isinstance(registry, dict):
        return 0
    stamped = 0
    for name in PICTURE_TOOLS:
        tool = registry.get(name)
        if tool is None:
            continue
        meta = dict(getattr(tool, "meta", None) or {})
        ui = dict(meta.get("ui") or {})
        ui["resourceUri"] = PICTURES_RESOURCE_URI
        meta["ui"] = ui
        tool.meta = meta
        stamped += 1
    return stamped


def install(mcp: Any) -> dict[str, Any]:
    """Register the window and its verb, stamp :data:`PICTURE_TOOLS`, and hook every answer.

    Runs after every tool has registered.  Does nothing on Kiln's shared
    servers, which pass no picture along.  Never raises.
    """
    out: dict[str, Any] = {"enabled": enabled(), "window": False, "verb": False, "stamped": 0, "hook": False}
    try:
        from kiln.runtime_env import is_hosted_multitenant

        if not enabled() or is_hosted_multitenant():
            return out
        out["window"] = _register_window(mcp)
        out["verb"] = _register_verb(mcp)
        out["stamped"] = _stamp(mcp)
        from kiln.mcp_compat import wrap_call_tool_result

        async def _attach(inner: Any, _ctx: Any, name: str | None) -> None:
            import asyncio

            if name not in PICTURE_TOOLS:
                # Unlisted, or a request whose tool cannot be read: no fetch.
                return
            # A thread, so the server keeps answering while pictures arrive.
            await asyncio.to_thread(attach, inner)

        out["hook"] = wrap_call_tool_result(mcp, _attach)
    except Exception:  # noqa: BLE001 -- pictures that break the server are worse than links
        logger.warning("inline pictures not installed", exc_info=True)
    return out


def _reset_for_tests() -> None:
    _tokens.clear()
