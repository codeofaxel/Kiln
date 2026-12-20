"""What a real print taught Kiln is said once, and an offer kept at the
same moment is kept.

The news waiting for the person's next reply is one file that several
threads change: the print's end keeps what it taught, the first-print
offer is kept on its own thread, and a reply takes the news.  A reply taking
the news while an offer was being kept could leave the lesson to be said a
second time (public CI saw "Kiln learned how your printer ends a print."
twice).  Every change to the file now holds one lock.
"""

from __future__ import annotations

import threading
import time

from kiln import bench


class _Printer:
    serial = "NEWSONCE0001"


def test_a_lesson_is_said_once_and_an_offer_kept_beside_it_is_not_lost(monkeypatch):
    real_read = bench._read_pending

    def slow_read():
        found = real_read()
        time.sleep(0.002)  # the window two threads met in
        return found

    monkeypatch.setattr(bench, "_read_pending", slow_read)
    for round_ in range(40):
        bench.note_learned(_Printer(), "creality_ender3", "end")
        start = threading.Barrier(2)
        taken: list[dict] = []

        def take():
            start.wait()
            taken.append(bench.take_news())

        def offer():
            start.wait()
            bench.keep_for_next_reply("unit-news", {"round": round_})

        threads = [threading.Thread(target=take), threading.Thread(target=offer)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        taken.append(bench.take_news())
        said = [line for block in taken for line in block["said"]]
        offers = [o for block in taken for o in block["offers"]]
        assert len(said) == 1, (round_, taken)
        assert len(offers) == 1, (round_, taken)
