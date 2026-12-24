"""Whose a print is: whose Kiln account hears how it ended.

It is written on the print's row in the step that makes the row, for a print
Kiln starts as it starts, and nothing changes it later (``account_at_start``):

* the account this computer is signed in to, as a one-way code
  (:func:`kiln.auth_session.account_code_on_file`);
* :data:`SIGNED_OUT`: nobody is signed in;
* :data:`KEPT_HERE`: the person keeps the print on this computer, because its
  design is locked to it or their print history is kept on it.

A print goes to the account written on it and to no other, whoever is signed
in by the time it is sent.  The other two never go anywhere.  A print Kiln did
not start is written down the same way as Kiln first hears of it, marked with
:data:`NOT_STARTED_HERE`, and goes only when it is of a kept version or names
a start Kiln's servers recorded.

A row that says nothing is from before the moment this computer began to write
it down (:data:`SINCE_SETTING`).  Such a row goes to whichever account is
signed in as it is sent, when it is of a kept version or names a start, and is
never written an account.  One that says nothing and is no older than that
goes nowhere.

Which accounts a row was sent to is written down before each send, apart from
whether it was taken (``account_sent_to``), so a print the person forgets is
forgotten by every one of them
(:meth:`kiln.persistence.KilnDB.forget_prints`).  :data:`SOMEWHERE` stands
for one nobody wrote down.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

SIGNED_OUT = "signed_out"
KEPT_HERE = "kept_here"
#: Before the code of the account signed in as Kiln first heard of a print it
#: did not start.
NOT_STARTED_HERE = "not_started:"
#: In ``account_sent_to``: an account nobody wrote down.
SOMEWHERE = "?"
#: The setting that holds when this computer began to write down whose each
#: print is (a time, in seconds).
SINCE_SETTING = "print_accounts_since"


def whose(row: dict[str, Any], *, started: bool) -> str:
    """Whose the print *row* is being made for is, as its row keeps it.
    *started* is whether Kiln starts it.  Never raises: a print whose account
    cannot be settled is kept here.

    A design that cannot be looked up just now does not keep the print here
    for good: the row says whose it is, and is held back until the design can
    be read (:func:`kiln.outcome_courier.locked_here`)."""
    try:
        from kiln import print_keeping
        from kiln.auth_session import account_code_on_file
        from kiln.outcome_courier import locked_here

        if row.get("kept") == print_keeping.LOCAL or locked_here(row):
            return KEPT_HERE
        account = account_code_on_file()
        if not account:
            return SIGNED_OUT
        return account if started else NOT_STARTED_HERE + account
    except Exception:  # noqa: BLE001 -- a print is told to nobody rather than to a guess
        logger.debug("whose a print is was not settled", exc_info=True)
        return KEPT_HERE


def already_with(row: dict[str, Any]) -> str | None:
    """Who has the print *row* is being made for already, as
    ``account_sent_to`` keeps it: the account that handed its start an id,
    which keeps the print under that id.  ``None`` when no id was handed."""
    if not row.get("account_sync_id"):
        return None
    from kiln.auth_session import account_code_on_file

    return account_code_on_file() or SOMEWHERE
