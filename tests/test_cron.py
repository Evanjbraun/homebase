from __future__ import annotations

from datetime import datetime

import pytest

from homebase.cron import Cron
from homebase.hours import in_window


def test_weekday_digest_times() -> None:
    c = Cron("30 8 * * 1-5")
    assert c.matches(datetime(2026, 12, 7, 8, 30))  # Monday
    assert not c.matches(datetime(2026, 12, 6, 8, 30))  # Sunday
    # Friday 13:00 -> next is Monday 08:30
    assert c.next_after(datetime(2026, 12, 11, 13, 0)) == datetime(2026, 12, 14, 8, 30)


def test_steps_lists_and_sunday_as_7() -> None:
    assert Cron("*/15 * * * *").minutes == {0, 15, 30, 45}
    assert Cron("0 9,17 * * 7").matches(datetime(2026, 12, 6, 17, 0))


@pytest.mark.parametrize("bad", ["* * * *", "60 * * * *", "*/0 * * * *", "5-1 * * * *"])
def test_invalid(bad: str) -> None:
    with pytest.raises(ValueError):
        Cron(bad)


def test_windows_wrap_midnight() -> None:
    from datetime import time

    assert in_window(time(23, 0), "18:00-08:00")
    assert in_window(time(7, 59), "18:00-08:00")
    assert not in_window(time(8, 0), "18:00-08:00")
    assert in_window(time(9, 0), "08:00-18:00")
    assert not in_window(time(9, 0), "")
