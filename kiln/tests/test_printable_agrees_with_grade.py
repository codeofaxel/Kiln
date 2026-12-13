"""A printability report never says "grade F" and "printable" together.

The printable verdict is read off the same ladder as the letter, because
the agent reads the flag and is who offers to print.
"""

from __future__ import annotations

from kiln.printability import _apply_placement_check

# A part well inside a bed, so placement adds no fault and the verdict is the
# score's alone.
_ON_THE_BED = {"x_min": 10.0, "x_max": 60.0, "y_min": 10.0, "y_max": 60.0, "z_min": 0.0, "z_max": 40.0}
_BED = (256.0, 256.0, 256.0)


def test_every_score_is_printable_exactly_when_it_grades_above_f():
    for score in range(101):
        _, grade, printable, faults = _apply_placement_check(score, [], dict(_ON_THE_BED), build_volume=_BED)
        assert faults == [], faults
        assert printable == (grade != "F"), f"score {score}: grade {grade}, printable {printable}"


def test_the_headphone_stand_score_is_not_printable():
    # A part graded F for overhangs and bridging must not be called
    # printable by the report.
    _, grade, printable, _ = _apply_placement_check(54, [], dict(_ON_THE_BED), build_volume=_BED)
    assert (grade, printable) == ("F", False)
