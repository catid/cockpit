from __future__ import annotations

from cockpit.retry import BackoffPolicy, RetryTracker


def test_backoff_grows_and_caps() -> None:
    policy = BackoffPolicy(min_delay_s=1.0, max_delay_s=5.0, factor=2.0)
    tracker = RetryTracker(policy=policy)

    assert tracker.failure() == 1.0
    assert tracker.failure() == 2.0
    assert tracker.failure() == 4.0
    assert tracker.failure() == 5.0
    tracker.success()
    assert tracker.failure() == 1.0
