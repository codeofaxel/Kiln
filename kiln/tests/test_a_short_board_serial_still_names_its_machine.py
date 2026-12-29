"""A board serial that lost its leading zeros still names its machine.

Some printers hand over their board's serial without its leading zeros, so a
real id can be seven characters or fewer.  It still tells one machine from
another.  A serial a board fills in with nothing does not.
"""

from __future__ import annotations

import pytest

from kiln.machine_repairs import names_one_machine


@pytest.mark.parametrize("serial", ["898bdb4", "b898bdb4", "1a2b3c", "00000000b898bdb4", "10000000a1b2c3d4", "0898bdb4"])
def test_a_real_serial_names_one_machine(serial):
    assert names_one_machine(serial)


@pytest.mark.parametrize("serial", ["0", "00000000", "", None, "unknown", "none", "ffffffff", "1", "123", "abc", "12345", "123456", "1234567", "00001234", "aabbaa", "0000abab"])
def test_a_serial_filled_in_with_nothing_names_no_machine(serial):
    assert not names_one_machine(serial)
