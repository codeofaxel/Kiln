"""What a person is told when no printer is set up in Kiln.

Every printer door says :data:`NO_PRINTER_MESSAGE`.  A door the person asked
to PRINT with says more: nothing was sent to print, and a print service can
make the part and mail it.  Those doors are the tools :func:`asked_to_print`
names and the terminal's own print commands
(``kiln.cli.main._adapter_to_print``).  Every other door keeps the short
sentence, because nobody asked it for a print.
"""

from __future__ import annotations

from typing import Any

#: The code beside every sentence here.  The print monitor panels read it to
#: show setup rather than "printer offline".
NO_PRINTER_CODE = "NO_PRINTER_CONFIGURED"

#: The one sentence a person reads when a printer door finds none set up.
#: No tool names: what to do next is the agent's to offer.
NO_PRINTER_MESSAGE = "No printer is set up in Kiln yet."

#: How the answer to "print this" opens, in chat and at a terminal.
SET_ONE_UP_OR_MAIL_IT = (
    "No printer is set up in Kiln yet, so nothing was sent to print. You can set one up now. "
    "Or Kiln can get a price to have a print service make this and mail it. "
    "A price needs the country it ships to, and asking for one orders nothing."
)

#: How it ends: what "you" do once you order.
CHECK_THEN_PAY = (
    "check the part and the address, then pay on the print service's page. Nothing is printed until you pay."
)

#: What a person who asked to print is told in chat.
ASKED_TO_PRINT = f"{SET_ONE_UP_OR_MAIL_IT} When you're ready to order, say so here: you {CHECK_THEN_PAY}"

#: What the agent does with a yes to the mailed print.
MAIL_IT_HINT = "If they want it mailed, ask which country it ships to, then get the price with fulfillment_quote."

#: Every tool a person asks to print with: each one starts a print or queues
#: one, itself or through a helper.  ``tests/test_print_with_no_printer.py``
#: reads the source for them and fails when this set and the source differ.
PRINT_TOOLS = frozenset(
    {
        "download_and_upload",
        "generate_and_print",
        "multi_color_copies",
        "multi_copy_print",
        "multi_material_print",
        "plan_multi_copy_split",
        "print_plate_object",
        "reprint_with_material",
        "retry_print_with_fix",
        "run_quick_print",
        "run_reslice_and_print",
        "slice_and_print",
        "smart_reprint",
        "start_monitored_print",
        "start_print",
        "submit_job",
    }
)

#: The check an agent runs before every print.  It starts nothing, so it
#: answers like a print only when it was handed the file to print.
CHECKS_BEFORE_A_PRINT = frozenset({"preflight_check"})
_FILE_TO_PRINT = ("file_path", "remote_file")


def before_a_print(tool: str | None) -> bool:
    """Whether an agent runs *tool* to print or on the way to a print."""
    return tool in PRINT_TOOLS or tool in CHECKS_BEFORE_A_PRINT


def asked_to_print(tool: str | None, arguments: dict[str, Any]) -> bool:
    """Whether a person whose agent called *tool* with *arguments* asked for
    a print of something."""
    return tool in PRINT_TOOLS or (before_a_print(tool) and any(arguments.get(name) for name in _FILE_TO_PRINT))
