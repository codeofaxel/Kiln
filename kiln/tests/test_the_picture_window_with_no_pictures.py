"""An answer with no pictures leaves no blank strip in the chat.

The picture window opens for every answer of a tool that can carry pictures,
and many of those answers carry none: a list of guides to pick from, the word
about power, a refusal.  The window's own script is run here, in Node, with a
stand-in page, and is handed both kinds of answer.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from kiln import pictures_to_show as pts

_HARNESS = r"""
const sent = [];
function el(tag) {
  return { tag, children: [], className: "", textContent: "", offsetWidth: 600, offsetHeight: 300,
    get firstChild() { return this.children[0] || null; },
    appendChild(c) { this.children.push(c); return c; },
    removeChild(c) { this.children.splice(this.children.indexOf(c), 1); },
    remove() {} };
}
const main = el("main"), body = el("body");
let onMessage = null;
globalThis.document = { body, createElement: el, getElementById: () => main };
globalThis.window = { parent: { postMessage: (m) => sent.push(m) },
  addEventListener: (_, fn) => { onMessage = fn; } };
globalThis.setTimeout = (fn) => fn();
new Function(SCRIPT)();
const init = sent.find((m) => m.method === "ui/initialize");
onMessage({ data: { jsonrpc: "2.0", id: init.id, result: { hostCapabilities: {} } } });
Promise.resolve().then(() => Promise.resolve()).then(() => {
  onMessage({ data: { jsonrpc: "2.0", method: "ui/notifications/tool-result",
    params: { structuredContent: REPLY } } });
  const sizes = sent.filter((m) => m.method === "ui/notifications/size-changed");
  console.log(JSON.stringify({ shown: body.className, figures: main.children.length,
    height: sizes[sizes.length - 1].params.height }));
});
"""


def _window_after(reply: dict) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is not installed here")
    script = re.search(r"<script>(.*)</script>", pts.PANEL_HTML, re.S).group(1)
    program = f"const SCRIPT = {json.dumps(script)};\nconst REPLY = {json.dumps(reply)};\n{_HARNESS}"
    done = subprocess.run([node, "-e", program], capture_output=True, text=True, timeout=30, check=True)
    return json.loads(done.stdout)


_ONE = {"url": "https://example.com/a.png", "alt": "a clasp", "credit": "Image: the maker"}


@pytest.mark.parametrize(
    "reply",
    [{"choices": [{"guide": "one"}, {"guide": "two"}]}, {"pictures_to_show": []}, {}],
    ids=["a list of guides", "an empty list of pictures", "nothing at all"],
)
def test_an_answer_with_no_pictures_takes_no_room(reply):
    seen = _window_after(reply)
    assert seen == {"shown": "", "figures": 0, "height": 0}


def test_an_answer_with_a_picture_is_shown_at_its_own_height():
    seen = _window_after({"pictures_to_show": [_ONE]})
    assert seen == {"shown": "has", "figures": 1, "height": 300}


def test_the_window_paints_nothing_until_it_has_a_picture():
    style = re.search(r"<style>(.*)</style>", pts.PANEL_HTML, re.S).group(1)
    plain_body = re.search(r"\n\s*body\{([^}]*)\}", style).group(1)
    assert "background:transparent" in plain_body
    assert re.search(r"\n\s*main\{display:none\}", style)
