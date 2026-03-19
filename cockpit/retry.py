from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class BackoffPolicy:
    min_delay_s: float = 1.0
    max_delay_s: float = 30.0
    factor: float = 2.0

    def delay_for_attempt(self, attempt: int) -> float:
        if attempt <= 0:
            return self.min_delay_s
        delay = self.min_delay_s * (self.factor ** (attempt - 1))
        return min(self.max_delay_s, delay)


@dataclass(slots=True)
class RetryTracker:
    policy: BackoffPolicy
    attempt: int = 0

    def success(self) -> None:
        self.attempt = 0

    def failure(self) -> float:
        self.attempt += 1
        return self.policy.delay_for_attempt(self.attempt)
