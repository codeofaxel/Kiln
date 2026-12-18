"""Found-models plugin: a model file on this computer, found by its name.

One tool.  The web and the AI apps reach it through the Kiln bridge when a
person asks to print something again that is not in their Kiln account
(:mod:`kiln.found_models`).

Auto-discovered by :func:`~kiln.plugin_loader.register_all_plugins`.
"""

from __future__ import annotations

import logging
from typing import Any

from kiln import plain_words as _plain_words
from kiln.tool_annotations import creates

_logger = logging.getLogger(__name__)


class _FoundModelsToolsPlugin:
    """Tools:
        - find_model_file
    """

    @property
    def name(self) -> str:
        return "found_models_tools"

    @property
    def description(self) -> str:
        return "Find a model file on this computer by its name"

    def register(self, mcp: Any) -> None:
        """Register the tool with the MCP server."""

        @mcp.tool(annotations=creates("Find a model file on this computer"))
        def find_model_file(name: str = "", folder: str = "", pick: str = "", printer_name: str = "") -> dict:
            """Find a model file on this computer by what the person calls it,
            and send the one they pick to their own Kiln account to print.

            For "print my phone stand again" when the design is not in the
            person's Kiln account.  Call it with ``name`` to look; show the
            person every match with its picture and ask which one; then call
            it again with that match's ``pick`` and the printer's name.  The
            file leaves this computer only after the person has approved
            printing it on that printer, on their phone or in the Kiln
            Monitor: until then the answer is ``APPROVAL_NEEDED`` and they
            have been asked.  When they say they approved, call again with
            the same ``pick`` and ``printer_name``.

            Kiln looks in its own folders on this computer and, when
            ``folder`` names one, in the person's Downloads, Desktop or
            Documents.  It never looks anywhere else and never says where a
            file is.  Free on every plan.

            Args:
                name: What the person calls the file ("phone stand").
                folder: ``"downloads"``, ``"desktop"`` or ``"documents"``,
                    only when the person names that folder.
                pick: A match's ``pick`` from an earlier call, to send it.
                printer_name: With ``pick``: the printer it will print on.

            Returns:
                Looking: ``{"success": True, "matches": [{"choice", "pick",
                "name", "size_bytes", "changed_at", "picture",
                "picture_png"?}], "more", "pick_expires_in_s"}``.
                Sending: ``{"success": True, "artifact_token", "name",
                "size_bytes", "printer_name"}``.
                Otherwise ``{"success": False, "code", "message"}``.
            """
            import kiln.server as _srv

            if err := _srv._check_auth("files"):
                return err
            if _srv._hosted_now():
                return {
                    "success": False,
                    "code": "ON_YOUR_COMPUTER_ONLY",
                    "message": (
                        "This looks for a file on the computer attached to your printer, so it runs "
                        "there, through your Kiln bridge, and not on Kiln's servers."
                    ),
                }
            try:
                from kiln import found_models

                if str(pick or "").strip():
                    return found_models.hand_over(str(pick).strip(), str(printer_name or ""))
                return found_models.find(str(name or ""), str(folder or ""))
            except Exception as exc:  # noqa: BLE001 -- a tool answers, never raises
                _logger.exception("find_model_file failed")
                return {
                    "success": False,
                    "code": "INTERNAL_ERROR",
                    "message": f"Kiln couldn't finish looking for that file: {_plain_words.said(exc)}.",
                    **_plain_words.detail_field(exc),
                }


plugin = _FoundModelsToolsPlugin()
