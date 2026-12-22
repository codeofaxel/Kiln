"""Kiln's look on a video of a print that another app made.

Auto-discovered by :func:`~kiln.plugin_loader.register_all_plugins` --
no manual imports needed.
"""

from __future__ import annotations

from typing import Any

from kiln.tool_annotations import destructive


class _PrintVideoOutsideToolsPlugin:
    """Tools:
    - add_kiln_look_to_video
    """

    @property
    def name(self) -> str:
        return "print_video_outside_tools"

    @property
    def description(self) -> str:
        return "Kiln's logo and end card on a timelapse another app made"

    def register(self, mcp: Any) -> None:
        @mcp.tool(annotations=destructive("Add Kiln's look to a print video"))
        def add_kiln_look_to_video(video_path: str, design_id: str = "", version_id: str = "") -> dict[str, Any]:
            """Add Kiln's small logo and end card to a video of a print that
            a printer or its maker's app made (the timelapse many printers
            record on their own), and save it as a new video ready to share.

            Use it when the person gives you a video file of a print and asks
            for Kiln's look on it.  Any printer's timelapse is read the same
            way, in any shape (wide, upright or square).  Kiln does not fetch
            the file from the printer: the person saves it from the printer
            or its app first.  Kiln does not work out which print a video is
            of: the person says which design it is, or the end card shows no
            design.  The footage is kept as it is (every
            frame, its own size and speed, no bars); the logo sits in a
            corner and the end card follows the last frame.  The new video is
            saved among the person's print videos on this computer; their own
            file is never changed.  No picture or video leaves the computer.
            Free on every Kiln plan, with the logo and end card on; needs a
            Kiln account and Kiln's free video helper.

            Args:
                video_path: The video file on this computer.
                design_id: The person's own Kiln design that was printed, when
                    they name one, so the end card can name it and show it.
                version_id: The version of that design that was printed.

            Returns ``{"success", "path", "said"}``: tell the person ``said``
            as written.  On a refusal, ``error`` says why; when it carries
            ``say_rule`` and ``then``, follow ``say_rule``.
            """
            import kiln.server as _srv
            from kiln.print_video_outside import add_the_look

            # Making a new file from the person's own is a make, as the
            # other making doors are.
            if err := _srv._check_auth("generate"):
                return err
            return add_the_look(video_path, design_id=design_id, version_id=version_id)


plugin = _PrintVideoOutsideToolsPlugin()
