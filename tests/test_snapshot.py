from __future__ import annotations

from datetime import datetime, timedelta, timezone

from cockpit.snapshot import normalize_capture, update_snapshot


def test_normalize_capture_strips_ansi_and_trailing_space() -> None:
    raw = "\x1b[31mhello\tworld \x1b[0m\r\nline 2   \r\n\r\n"
    assert normalize_capture(raw) == "hello    world\nline 2"


def test_snapshot_settles_after_one_unchanged_poll() -> None:
    start = datetime(2026, 3, 18, tzinfo=timezone.utc)
    first = update_snapshot(None, "ai:$1", "hello\n", now=start)
    assert first.dirty is True
    assert first.last_settled_capture == ""

    second = update_snapshot(first, "ai:$1", "hello\n", now=start + timedelta(seconds=2))
    assert second.dirty is False
    assert second.last_settled_capture == "hello"
    assert second.last_settled_diff

    third = update_snapshot(second, "ai:$1", "hello\nchanged\n", now=start + timedelta(seconds=4))
    assert third.dirty is True
    assert third.last_settled_capture == "hello"

    fourth = update_snapshot(third, "ai:$1", "hello\nchanged\n", now=start + timedelta(seconds=6))
    assert fourth.dirty is False
    assert fourth.last_settled_capture == "hello\nchanged"
    assert "+changed" in fourth.last_settled_diff
