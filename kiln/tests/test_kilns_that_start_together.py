"""Kilns that start at the same moment, on a computer where Kiln has never run.

Each AI app starts a Kiln of its own, and so does the login service, so a
computer that turns on, or that has just taken an update, starts several at
once.  Each sets up the same database, and every one of them has to start.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AT_ONCE, TIMES = 4, 3
OPEN_IT = """
import sys, time
sys.modules["kiln_pro"] = None
from kiln.persistence import KilnDB
at = float(sys.argv[2])
while time.time() < at:
    pass
KilnDB(sys.argv[1])
"""


def test_they_all_start(tmp_path) -> None:
    for turn in range(TIMES):
        database, at = tmp_path / str(turn) / "kiln.db", time.time() + 3.0
        kilns = [
            subprocess.Popen(
                [sys.executable, "-c", OPEN_IT, str(database), str(at)], stderr=subprocess.PIPE, text=True, encoding="utf-8",
                env={**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "PYTHONPATH": str(ROOT / "src")},
            )
            for _ in range(AT_ONCE)
        ]
        said = [kiln.communicate(timeout=60)[1] for kiln in kilns]
        assert [kiln.returncode for kiln in kilns] == [0] * AT_ONCE, "\n".join(said)[-1500:]


def test_a_new_install_is_still_known_as_one(tmp_path) -> None:
    """What the first Kiln leaves beside its database is not taken for an older Kiln's."""
    kept = {name: os.environ[name] for name in ("PATH", "SYSTEMROOT", "TEMP", "TMP") if name in os.environ}
    begun = subprocess.run(
        [sys.executable, "-c", f"{OPEN_IT}\nfrom kiln import print_lineage as p\nprint(p._load().get(p.MADE_SINCE_KEY))",
         str(tmp_path / ".kiln" / "kiln.db"), "0"],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
        env={**kept, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "KILN_ALLOW_REAL_HOME": "1", "PYTHONPATH": str(ROOT / "src")},
    )
    assert begun.stdout.split()[-1:] == ["0.0"], begun.stdout + begun.stderr[-1500:]
    assert (tmp_path / ".kiln" / "kiln.db.setup.lock").exists()
