"""A person who says they took the print off the bed is heard, when that can
only mean the bed is empty.

WHAT THIS PINS
--------------
* which words say the print was taken off, and which do not: words about
  anything but the print, words that leave something on the bed, a hedge, a
  question, what they will do, a request, a negation and a bare yes say
  nothing;
* one part on record: the words clear it, as a passed-on "bed clear" does,
  with the words kept;
* several parts, a part nobody named, or no part on record: nothing is
  recorded as clear and the reply asks one question;
* they clear it only when the printer itself says no job is on it.  With one
  in progress the words are about another print, and a printer that does not
  say, for whatever reason, leaves the question to the person;
* the person's own "it is not clear" stands until they answer Kiln
  themselves;
* an app that can draw a dialog asks the person, in words that say what
  their assistant passed on;
* the apostrophe a phone types reads as the one a keyboard does.

Everything is asked of the registered tool, the way a connected app calls it.
"""

from __future__ import annotations

import threading
import time

import pytest

from kiln import plate_state, server
from kiln.plate_state import PlateJob
from kiln.printers.base import PrinterStatus
from tests._approval_bench import PRINTER, open_shop, refusal_code, reset
from tests._chat_words import reads_as_chat
from tests.test_bridge_carries_the_bed_answer import NOT_AT_REST, _reading

JAR = PlateJob(file="jar_v2.gcode", max_z_mm=42.0)
COASTER = PlateJob(file="coaster.gcode", max_z_mm=4.0)
QUESTION = '"Is the bed empty now?"'
#: The question as the person reads it in a reply.
ASKED = "Is the bed empty now?"

TAKEN_OFF = [
    "I took it off", "took it off", "Took it off.", "TOOK IT OFF!", "took the print off", "took the print off the bed",
    "I took the part off the plate", "I've taken it off", "ive taken it off", "I have taken the print off the bed",
    "just took it off", "I already took it off", "took it off just now", "took off the print", "took it off of the bed",
    "removed it", "I removed it", "I've removed the print", "removed the part from the bed", "removed it from the printer",
    "print removed", "it's been removed", "the print has been removed from the plate", "it's off the printer",
    "it\u2019s off the printer", "its off the bed", "it is off the bed now", "the print is off the build plate",
    "print's off the plate, grabbed it", "pulled the part off", "pulled it off the bed", "popped it off",
    "peeled it off the plate", "got it off", "picked it up off the bed", "took the last print off",
    "took the model off the bed", "took it out of the printer", "it's out of the printer",
    # What people put around it.
    "yep, took it off", "ok took it off", "done, took it off, thanks", "btw I took it off", "took it off, looks great",
    "I took it off and it came out great", "took it off, start the next one", "took it off\nprint the next one",
    "it's off the bed, go ahead", "I did, it's off the bed", "No, I took it off", "finally got it off the bed",
    '"took it off"',
]

NOT_TAKEN_OFF = {
    "something other than the print": [
        "took the supports off", "removed the brim", "took the tape off", "took it off the spool", "took it off my list",
        "took the skirt off", "removed the raft", "took the spool off the printer", "took the cover off the printer",
        "took the print head off", "removed the print head", "took the part cooling fan off", "took the plate off",
        "took the plate off the printer", "removed the bed", "took the print bed off", "removed it from the queue",
        "removed it from my library", "removed the model", "took it offline", "took it off hold", "turned it off",
        "switched the printer off", "took the printer off the shelf", "removed it from the printer's memory",
        "it's off the plate in the slicer", "removed the object from the plate", "removed the model from the plate",
        "removed the part from the design", "took it off the other printer", "it's off the printer list",
    ],
    "a figure of speech": ["pulled it off", "we pulled it off!", "pulled off the print", "the print has taken off"],
    "it may be loose, or not all of it": [
        "it's off", "the print is off", "it came off", "it came off the bed", "it popped off the bed",
        "the print came off halfway", "it's off the bed on one side", "it's halfway off the bed",
        "a corner is off the bed", "took one off", "took one of them off", "took half of it off", "took most of it off",
        "took a part off", "took them off", "took the first one off", "took it off but the brim stayed",
        "took it off, the other one is still there", "took it off and put it back",
        "took it off the bed, left the purge line", "took it off yesterday", "took it off an hour ago",
    ],
    "a hedge": [
        "I think I took it off", "pretty sure I took it off", "probably took it off", "took it off, I guess",
        "should be off the bed", "I believe it's off the bed", "might have taken it off", "took it off, I hope",
    ],
    "a question": [
        "did you take it off?", "did I take it off", "is it off the bed?", "took it off?", "has it been removed",
        "took it off, right?", "is it off the printer",
    ],
    "what they will do": [
        "I'll take it off", "I\u2019ll take it off", "I will take it off", "going to take it off", "gonna remove it",
        "taking it off now", "about to take it off", "I'll remove it later", "once I took it off", "when it's off the bed",
    ],
    "a request": [
        "take it off for me", "take it off", "remove it", "please remove it", "can you take it off", "get it off the bed",
        "I want it off the bed", "it needs to be taken off", "let me take it off",
    ],
    "a negation": [
        "I didn't take it off", "I didn\u2019t take it off", "I haven't taken it off", "I haven\u2019t removed it",
        "I have not taken it off", "never took it off", "it's not off the bed", "it isn't off the bed",
        "it isn\u2019t off the bed", "nobody took it off", "couldn't get it off", "still haven't removed it",
    ],
    "somebody else's word": ["he took it off", "you took it off", "my wife took it off the bed", "someone removed it"],
    "nothing by itself": [
        "yes", "done", "yep", "ok", "grabbed it", "got it", "removed", "off", "", "   ", "it's in my hand", "looks great",
        "start the next one",
    ],
    "more than a person types": ["I took it off. " * 14],
}


@pytest.fixture
def shop(monkeypatch, tmp_path):
    yield open_shop(monkeypatch, tmp_path)
    reset()


def _tell(shop, words: str) -> dict:
    """The assistant passes on what the person typed."""
    return shop.call("look_at_plate", printer_name=PRINTER, person_says=words)


def _holds(shop, *jobs: PlateJob) -> None:
    for n, job in enumerate(jobs):
        plate_state.mark_occupied(shop.printer, job, keep_previous=n > 0)
    assert len(plate_state.read(shop.printer).jobs) == len(jobs)


def _an_app_with_a_dialog(monkeypatch, answer: str) -> list[str]:
    asked: list[str] = []

    async def _yes_or_no(ctx, message, **_kw):
        asked.append(message)
        return answer

    monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: True)
    monkeypatch.setattr("kiln.screen_code.host_dialog_hook", lambda *_a, **_k: None)
    monkeypatch.setattr("kiln.mcp_compat.ask_user_yes_or_no", _yes_or_no)
    return asked


class TestOnePartOnRecord:
    @pytest.mark.parametrize("words", TAKEN_OFF)
    def test_the_ways_a_person_says_it_clear_the_bed(self, shop, words):
        _holds(shop, JAR)
        out = _tell(shop, words)
        assert out.get("success") is True, (words, out)
        assert out["recorded_as"] == "the person's words, passed on by you"
        state = plate_state.read(shop.printer)
        assert state.clear and state.source == plate_state.SAID_IN_CHAT
        assert f'the person typed: "{" ".join(words.split())}"' in state.note

    @pytest.mark.parametrize(
        "words", [w for said in NOT_TAKEN_OFF.values() for w in said],
        ids=[f"{why}: {w[:40]!r}" for why, said in NOT_TAKEN_OFF.items() for w in said],
    )
    def test_everything_else_leaves_the_part_on_record(self, shop, words):
        _holds(shop, JAR)
        out = _tell(shop, words)
        state = plate_state.read(shop.printer)
        assert state.occupied and [j.file for j in state.jobs] == ["jar_v2.gcode"], (words, out)

    def test_the_gate_every_start_asks_lets_the_next_print_by(self, shop):
        _holds(shop, JAR)
        refused = plate_state.start_refusal(shop.printer, file_name="tag.gcode")
        assert refused["error"]["code"] == plate_state.START_NOT_YET_CODE
        _tell(shop, "I took it off")
        assert plate_state.start_refusal(shop.printer, file_name="tag.gcode") is None

    def test_a_print_that_ended_unseen_is_noted_before_their_word_is(self, shop, monkeypatch):
        """The status read that finds the printer idle is what notes the
        ending, and an ending puts the part back on record."""
        _holds(shop, JAR)
        ask = shop.printer.get_state

        def _notes_the_ending():
            plate_state.mark_occupied(shop.printer, None, source="print_ended")
            return ask()

        monkeypatch.setattr(shop.printer, "get_state", _notes_the_ending)
        assert _tell(shop, "I took it off")["success"] is True
        assert plate_state.read(shop.printer).clear


def _asks(out: dict) -> str:
    """The reply records nothing and asks the one question."""
    message = out["error"]["message"]
    assert refusal_code(out) == "PLATE_ASK_IF_EMPTY", out
    assert message.endswith(f"and nothing was recorded as clear. {ASKED}") and message.count("?") == 1, message
    reads_as_chat(message)
    assert out["ask_the_person"]["question"] == ASKED
    assert out["ask_the_person"]["record"]["tool"] == "look_at_plate"
    return message


AT_WORK = ("printing", "paused", "busy", "cancelling", "a fault shown over a running job")


class TestOnlyAPrinterThatSaysItIsAtRest:
    """The record holds a print from the moment it starts, so the part on it
    may still be printing.  At rest is what the bridge calls at rest."""

    @pytest.fixture
    def says(self, shop, monkeypatch):
        """Set what the printer answers a status read with."""
        _holds(shop, JAR)

        def _set(answer) -> None:
            def _get_state():
                if isinstance(answer, Exception):
                    raise answer
                return answer() if callable(answer) else answer

            monkeypatch.setattr(shop.printer, "get_state", _get_state)

        return _set

    @pytest.mark.parametrize("now", [PrinterStatus.IDLE, PrinterStatus.ERROR], ids=["idle", "its last print failed"])
    def test_at_rest_the_words_clear_the_bed(self, shop, says, now):
        says(_reading(now))
        assert _tell(shop, "I took it off")["success"] is True
        assert plate_state.read(shop.printer).clear

    @pytest.mark.parametrize("now", AT_WORK)
    def test_with_a_job_in_progress_they_took_off_another_print(self, shop, says, now):
        says(NOT_AT_REST[now])
        out = _tell(shop, "I took it off")
        assert refusal_code(out) == "PLATE_PRINT_IN_PROGRESS", out
        assert out["error"]["message"] == (
            f"{PRINTER} has a print or another job in progress, so the print you took off is a different one, and "
            "nothing was recorded. If that is the print you took off, cancel it first, then say so again."
        )
        reads_as_chat(out["error"]["message"])
        assert out["record"]["tool"] == "look_at_plate" and out["record"]["printer_name"] == PRINTER
        assert plate_state.read(shop.printer).occupied

    @pytest.mark.parametrize("now", [n for n in NOT_AT_REST if n not in AT_WORK])
    def test_a_printer_that_does_not_say_clears_nothing_and_the_person_is_asked(self, shop, says, now):
        says(NOT_AT_REST[now])
        assert f"Kiln could not reach {PRINTER} to check" in _asks(_tell(shop, "I took it off"))
        assert plate_state.read(shop.printer).occupied
        # Their flat word needs nothing from the printer.
        assert _tell(shop, "it's empty")["success"] is True and plate_state.read(shop.printer).clear

    def test_a_printer_that_never_answers_is_not_waited_for(self, shop, says, monkeypatch):
        never = threading.Event()
        monkeypatch.setattr(plate_state, "PRINTING_ANSWER_WAIT_S", 0.05)
        says(lambda: never.wait(30))
        asked_at = time.monotonic()
        try:
            assert f"Kiln could not reach {PRINTER} to check" in _asks(_tell(shop, "I took it off"))
        finally:
            never.set()
        assert time.monotonic() - asked_at < 15 and plate_state.read(shop.printer).occupied

    @pytest.mark.parametrize("now", NOT_AT_REST)
    def test_a_bed_they_say_is_clear_needs_nothing_from_the_printer(self, shop, says, now):
        says(NOT_AT_REST[now])
        assert _tell(shop, "bed clear")["success"] is True and plate_state.read(shop.printer).clear


class TestTheRecordCannotSayThatWasAll:
    @pytest.mark.parametrize("words", ["I took it off", "removed it", "it's off the printer"])
    def test_several_parts_on_record_clear_nothing_and_the_reply_asks(self, shop, words):
        _holds(shop, JAR, COASTER)
        assert "jar v2 and coaster" in _asks(_tell(shop, words))
        state = plate_state.read(shop.printer)
        assert state.occupied and [j.file for j in state.jobs] == ["jar_v2.gcode", "coaster.gcode"]
        # The answer to that question is what settles it.
        assert _tell(shop, "yes, it's empty")["success"] is True and plate_state.read(shop.printer).clear

    def test_a_part_nobody_named_asks(self, shop):
        plate_state.mark_occupied(shop.printer, None, source="print_ended")
        _asks(_tell(shop, "I took it off"))
        assert plate_state.read(shop.printer).occupied

    def test_no_record_at_all_asks(self, shop):
        _asks(_tell(shop, "I took it off"))
        assert plate_state.read(shop.printer).status == "unknown"

    def test_a_bed_already_on_record_as_clear_stays_as_it_was(self, shop):
        plate_state.mark_clear(shop.printer, plate_state.SAID_DIRECTLY, note="kiln plate clear")
        before = plate_state.read(shop.printer)
        out = _tell(shop, "I took it off")
        assert out["success"] is True and out["recorded_as"] == "nothing new: the bed was already on record as clear"
        assert plate_state.read(shop.printer) == before


class TestTheirOwnNotClearStands:
    def test_words_passed_on_do_not_take_it_back(self, shop):
        _holds(shop, JAR)
        assert _tell(shop, "it's not clear")["success"] is True
        out = _tell(shop, "I took it off")
        assert out["success"] is True and out["recorded_as"] == "the person's words, passed on by you"
        assert "so Kiln asks them itself" in out["next"]
        state = plate_state.read(shop.printer)
        assert state.occupied and state.person_not_clear and state.clear_passed_on


class TestAnAppThatCanAskThem:
    def test_they_are_asked_and_the_question_says_what_was_passed_on(self, shop, monkeypatch):
        _holds(shop, JAR)
        asked = _an_app_with_a_dialog(monkeypatch, "yes")
        out = _tell(shop, "I took it off")
        assert out["recorded_as"] == "the person's own answer, in a dialog this app showed them"
        assert asked == [
            f"Is the bed on {PRINTER} empty right now?\n\n"
            "Your assistant says you told it you took the print off. Say yes only if nothing is on the bed."
        ]
        state = plate_state.read(shop.printer)
        assert state.clear and state.source == plate_state.SAID_DIRECTLY and '"I took it off"' in state.note

    def test_a_no_clears_nothing(self, shop, monkeypatch):
        _holds(shop, JAR)
        _an_app_with_a_dialog(monkeypatch, "no")
        assert refusal_code(_tell(shop, "I took it off")) == "PLATE_WORD_NOT_CONFIRMED"
        assert plate_state.read(shop.printer).occupied

    def test_words_that_say_the_bed_is_clear_are_asked_about_as_they_were(self, shop, monkeypatch):
        _holds(shop, JAR)
        asked = _an_app_with_a_dialog(monkeypatch, "yes")
        assert _tell(shop, "bed clear")["success"] is True
        assert asked == [server.bed_question(PRINTER)] and "you told it the bed is clear" in asked[0]

    @pytest.mark.parametrize("why", ["several parts", "a print in progress", "no answer from the printer", "not about the print"])
    def test_nobody_is_asked_about_words_that_do_not_settle_it(self, shop, monkeypatch, why):
        _holds(shop, JAR, *([COASTER] if why == "several parts" else []))
        shop.printer.status = {
            "a print in progress": PrinterStatus.PRINTING, "no answer from the printer": PrinterStatus.OFFLINE,
        }.get(why, PrinterStatus.IDLE)
        asked = _an_app_with_a_dialog(monkeypatch, "yes")
        out = _tell(shop, "took the supports off" if why == "not about the print" else "I took it off")
        assert out.get("success") is not True and asked == []
        assert plate_state.read(shop.printer).occupied


class TestTheApostropheAPhoneTypes:
    """A phone types a curly apostrophe.  Words with one read exactly as
    they do with a straight one, at every door that reads them."""

    @pytest.mark.parametrize("words", ["the bed isn\u2019t clear", "it isn\u2019t empty yet", "it ain\u2019t clear"])
    def test_not_clear_is_recorded_as_not_clear(self, shop, words):
        _holds(shop, JAR)
        out = _tell(shop, words)
        state = plate_state.read(shop.printer)
        assert state.occupied and state.person_not_clear, (words, out)

    @pytest.mark.parametrize(
        "words", ["it\u2019ll be empty", "it wasn\u2019t cleared", "the plate doesn\u2019t look clear", "I can\u2019t say it\u2019s clear"],
    )
    def test_words_that_do_not_say_it_clear_nothing(self, shop, words):
        _holds(shop, JAR)
        out = _tell(shop, words)
        assert refusal_code(out) == "INVALID_INPUT"
        assert out["error"]["message"] == (
            "That doesn't tell Kiln the bed is clear, so nothing was recorded. Say it plainly, like "
            '"bed clear", "the plate is empty" or "I took it off".'
        )
        reads_as_chat(out["error"]["message"])
        assert out["record"]["tool"] == "look_at_plate" and "person_says" in out["record"]
        assert plate_state.read(shop.printer).occupied

    def test_no_word_reads_one_way_from_a_phone_and_another_from_a_keyboard(self):
        said = [*TAKEN_OFF, *(w for group in NOT_TAKEN_OFF.values() for w in group)]
        said += ["the bed isn't clear", "it's clear", "bed's empty now", "it won't be clear", "I don't think it's empty", "it's not clear"]
        read = (plate_state.says_plate_is_clear, plate_state.says_plate_is_not_clear, plate_state.says_print_was_taken_off)
        for words in said:
            straight = words.replace("\u2019", "'")
            for reader in read:
                assert reader(straight) == reader(straight.replace("'", "\u2019")), (reader.__name__, words)


def test_the_tool_tells_an_agent_when_to_pass_it_on_and_what_a_photo_is_not():
    said = " ".join(server.mcp._tool_manager.get_tool("look_at_plate").description.split())
    assert '"I took it off"' in said
    assert "or that they took the print off" in said and "do not wait for a refusal" in said
    assert "A photo of the finished part is not a picture of the bed" in said and QUESTION in said


def test_words_with_two_readings_are_read_once_and_mean_the_same() -> None:
    import time

    from kiln import plate_state

    for words, said in (
        ("i took it off, do another print it looks nice", True), ("do another print, i took it off", True),
        ("i took it off, do another print it's off the printer", True), ("i took it off, print it", True),
        ("ready for the next print it came out great, i took it off", True), ("do another print it looks nice", False),
    ):
        assert plate_state.says_print_was_taken_off(words) is said, words
    began = time.process_time()
    assert plate_state._SAYS_TAKEN_OFF.fullmatch(("yes do another print it looks nice " * 20)[:660]) is None
    assert plate_state._SAYS_TAKEN_OFF.search("ok:" * 1_500) is None
    assert time.process_time() - began < 1.0
