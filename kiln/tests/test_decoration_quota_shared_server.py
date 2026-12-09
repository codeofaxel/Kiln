"""The decoration count on a server that answers many accounts.

One file in such a server's home is one count for every account, so the
counter keeps no count there: a Free account is never refused because other
accounts decorated.  A person's own install counts and refuses as before.
"""
from __future__ import annotations

from pathlib import Path

from kiln.decoration_quota import FREE_TIER_DECORATION_LIMIT, DecorationQuota
from kiln.runtime_env import hosted_multitenant


def _free(tmp_path: Path) -> DecorationQuota:
    tracker = DecorationQuota(quota_path=tmp_path / "decoration_usage.json")
    tracker._get_tier = lambda: "free"  # noqa: SLF001 -- test seam, no license lookup
    return tracker


def test_a_shared_server_keeps_no_count_and_refuses_no_one(tmp_path: Path) -> None:
    tracker = _free(tmp_path)
    with hosted_multitenant():
        for _ in range(FREE_TIER_DECORATION_LIMIT + 2):
            assert tracker.check_and_increment() == (True, None)
        tracker.increment()
        tracker.refund()
    assert not (tmp_path / "decoration_usage.json").exists()


def test_a_persons_own_install_still_counts_and_refuses(tmp_path: Path) -> None:
    tracker = _free(tmp_path)
    with hosted_multitenant(False):
        for _ in range(FREE_TIER_DECORATION_LIMIT):
            assert tracker.check_and_increment()[0] is True
        ok, error = tracker.check_and_increment()
    assert ok is False and error["code"] == "DECORATION_QUOTA_EXCEEDED"
    assert (tmp_path / "decoration_usage.json").exists()
