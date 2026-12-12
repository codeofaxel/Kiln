"""A printer adapter that can fetch a camera frame says it has a camera.

Every camera question Kiln asks of a printer (``has_camera``, the camera's
source, the picture of the plate before a print, the live view) reads the
adapter's own declaration: ``capabilities.can_snapshot``, or
``_has_own_camera`` where the printer says for itself whether a camera is
fitted.  An adapter whose ``get_snapshot`` fetches a frame and declares no
camera is a camera nobody asks: the frame is never taken.

Found from the code, so a new adapter is judged the day it is written:
every concrete :class:`~kiln.printers.base.PrinterAdapter` subclass.  One
that defines its own ``get_snapshot`` must declare the camera in one of
three ways: its ``capabilities`` sets ``can_snapshot`` to anything but
``False``; it defines ``_has_own_camera``; or it hands both questions to the
same backend (``capabilities`` returns ``self.<x>.capabilities`` and
``get_snapshot`` returns ``self.<x>.get_snapshot()``).

Honest bounds: the declaration is read from the class's own source, so a
``can_snapshot`` set from a value that is always false is taken as a
declaration; whether the camera answers is the adapter's own tests' to say.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import pkgutil
import textwrap

import kiln.printers
from kiln.printers.base import PrinterAdapter


def _adapters() -> list[type]:
    for info in pkgutil.iter_modules(kiln.printers.__path__):
        importlib.import_module(f"kiln.printers.{info.name}")
    found: list[type] = []
    stack = list(PrinterAdapter.__subclasses__())
    while stack:
        cls = stack.pop()
        stack.extend(cls.__subclasses__())
        if cls.__module__.startswith("kiln.printers.") and not inspect.isabstract(cls):
            found.append(cls)
    return sorted(set(found), key=lambda cls: cls.__qualname__)


def _methods(cls: type) -> dict[str, ast.FunctionDef]:
    tree = ast.parse(textwrap.dedent(inspect.getsource(cls)))
    body = tree.body[0].body  # type: ignore[attr-defined]
    return {node.name: node for node in body if isinstance(node, ast.FunctionDef)}


def _sets_a_camera(capabilities: ast.FunctionDef) -> bool:
    for node in ast.walk(capabilities):
        if isinstance(node, ast.keyword) and node.arg == "can_snapshot":
            return not (isinstance(node.value, ast.Constant) and node.value.value is False)
    return False


def _delegate_of(method: ast.FunctionDef, attr: str) -> str | None:
    """``x`` when *method*'s whole body returns ``self.x.<attr>`` (called or read)."""
    returns = [node for node in method.body if not isinstance(node, ast.Expr)]
    if len(returns) != 1 or not isinstance(returns[0], ast.Return):
        return None
    value = returns[0].value
    if isinstance(value, ast.Call):
        value = value.func
    if (
        isinstance(value, ast.Attribute)
        and value.attr == attr
        and isinstance(value.value, ast.Attribute)
        and isinstance(value.value.value, ast.Name)
        and value.value.value.id == "self"
    ):
        return value.value.attr
    return None


def _undeclared(cls: type) -> str | None:
    """Why *cls* fetches a frame it never declares, or ``None``."""
    methods = _methods(cls)
    if "get_snapshot" not in methods or "_has_own_camera" in methods:
        return None
    capabilities = methods.get("capabilities")
    if capabilities is not None and _sets_a_camera(capabilities):
        return None
    backend = _delegate_of(methods["get_snapshot"], "get_snapshot")
    if backend is not None and capabilities is not None and _delegate_of(capabilities, "capabilities") == backend:
        return None
    return (
        f"{cls.__qualname__} ({cls.__module__}) defines get_snapshot but declares no camera: "
        "set can_snapshot in its capabilities, or define _has_own_camera."
    )


def test_the_adapters_are_found() -> None:
    names = {cls.__name__ for cls in _adapters()}
    assert {"BambuAdapter", "OctoPrintAdapter", "MoonrakerAdapter", "PrusaLinkAdapter"} <= names


def test_every_adapter_that_fetches_a_frame_declares_its_camera() -> None:
    problems = [why for cls in _adapters() if (why := _undeclared(cls))]
    assert not problems, "\n".join(problems)


def test_the_check_finds_a_frame_nobody_declared() -> None:
    """The check fails the shape it exists for: a snapshot fetched, no camera said."""

    class _Silent(PrinterAdapter):  # noqa: D401 -- a stand-in, never instantiated
        @property
        def capabilities(self):  # type: ignore[override]
            from kiln.printers.base import PrinterCapabilities

            return PrinterCapabilities(can_upload=True)

        def get_snapshot(self) -> bytes | None:
            return b"frame"

    assert _undeclared(_Silent) is not None
