"""The terminal's side of :mod:`kiln.printer_added`: say the blocks, take the answers.

``kiln setup`` and the first-printer step of ``kiln bridge enable`` ask and
keep the answer; ``kiln auth`` takes no answers, so it says the offer and
what a yes is told.  Every sentence is the one Kiln's servers sent.
"""

from __future__ import annotations

import logging
from typing import Any

import click

logger = logging.getLogger(__name__)

__all__ = ["say_after_added", "say_before_print"]

#: How an answer is written in the offers ledger.
_LEDGER_ANSWER = {"yes": "yes", "later": "later", "never": "declined"}


def say_after_added(adapter: Any, printer_name: str, *, state: Any = None, ask: bool = True,
                    indent: str = "  ") -> dict[str, Any]:
    """Say what adding *printer_name* offers and asks
    (:func:`kiln.printer_added.after_added`) and, with *ask*, take the
    person's answers.  Returns the blocks, with ``answer`` set on each one
    answered.  Never raises."""
    try:
        from kiln import bench
        from kiln.printer_added import LEARN_KEY, STATUS_KEY, after_added

        unit = bench.unit_of(adapter)
        blocks = after_added(adapter, printer_name, state=state, ask_status=ask)
        check = blocks.get(STATUS_KEY)
        if check:
            click.echo()
            click.echo(f"{indent}{check['reading']}")
            matches = click.confirm(f"{indent}{check['question']}", default=True)
            word = "yes" if matches else "no"
            bench.note_status_answer(unit, matches)
            check["answer"] = word
            said = (check.get("said") or {}).get(word)
            if said:
                click.echo(f"{indent}{said}")
        learn = blocks.get(LEARN_KEY)
        if learn:
            _say_offer(learn, unit, ask=ask, indent=indent)
        return blocks
    except (click.Abort, KeyboardInterrupt):
        raise
    except Exception:  # noqa: BLE001 -- the printer is saved; an offer never undoes that
        logger.debug("printer added: nothing said in the terminal", exc_info=True)
        return {}


def _say_offer(learn: dict[str, Any], unit: str | None, *, ask: bool, indent: str) -> None:
    """Say one served offer and, with *ask*, take and keep the answer.  The
    lesson runs in the person's AI app, so a yes also waits for their next
    reply there, in the words the servers sent for it."""
    from kiln import bench

    said = learn.get("said") if isinstance(learn.get("said"), dict) else {}
    click.echo()
    click.echo(f"{indent}{learn['sentence']}")
    options = [o for o in learn.get("options") or [] if isinstance(o, str)]
    if not ask or not options:
        if said.get("yes_here"):
            click.echo(f"{indent}{said['yes_here']}")
        return
    click.echo(f"{indent}{learn['ask']}")
    default = learn.get("default") if learn.get("default") in options else None
    answer = click.prompt(f"{indent}Your answer", type=click.Choice(options, case_sensitive=False),
                          default=default).lower()
    if answer in _LEDGER_ANSWER:
        lesson = str(learn.get("lesson") or bench.MOTION)
        bench.note_offer(bench._offer_key(unit, lesson), answer=_LEDGER_ANSWER[answer])
        if answer == "yes":
            bench.keep_for_next_reply(unit, bench.kept_for(unit).get(lesson, {}).get("after_yes") or learn)
        else:
            bench.count("later" if answer == "later" else "declined", lesson)
    learn["answer"] = answer
    reply = said.get("yes_here" if answer == "yes" else answer)
    if reply:
        click.echo(f"{indent}{reply}")


def say_before_print(adapter: Any, *, ask: bool = True, indent: str = "") -> None:
    """After a terminal command starts a print: what Kiln's servers offer now
    (:func:`kiln.printer_added.ask_before_print`), said here and answered
    here; with *ask* false (a ``--json`` run), kept for the person's next
    reply in their AI app instead.  Never raises."""
    try:
        from kiln import bench
        from kiln.printer_added import ask_before_print

        learn = ask_before_print(adapter)
        if learn is None:
            return
        unit = bench.unit_of(adapter)
        if not ask:
            bench.keep_for_next_reply(unit, learn)
            return
        _say_offer(learn, unit, ask=True, indent=indent)
    except (click.Abort, KeyboardInterrupt):
        raise
    except Exception:  # noqa: BLE001 -- the print has started; an offer never undoes that
        logger.debug("before print: nothing said in the terminal", exc_info=True)
